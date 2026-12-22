import matplotlib.pyplot as plt
import numpy as np
import scipy.stats as stats
import os
import yfinance as yf
from matplotlib.patches import FancyBboxPatch, Patch
from matplotlib.patheffects import withStroke
from matplotlib.transforms import Bbox, IdentityTransform

# The per-ticker chart's stat boxes (ui/native/src/layout.rs draws them the same): padding around the text and
# corner radius (fractions of the font size), and the gap between their sections (fraction of a line)
BOX_PAD, BOX_RADIUS, SECTION_GAP = 0.6, 1.2, 0.5

BENCHMARKS = {
    "mag7":   ("MAGS", "Mag 7 (MAGS)"),
    "mags":   ("MAGS", "Mag 7 (MAGS)"),
    "nasdaq": ("QQQ",  "QQQ"),
    "qqq":    ("QQQ",  "QQQ"),
    "schd":   ("SCHD", "SCHD"),
    "smh":    ("SMH",  "SMH"),
    "igv":    ("IGV",  "IGV"),
    "spy":    ("SPY",  "S&P 500"),
}


def _trend_years(row):
    """Whole years of EPS behind the row's trailing trend (1-5), or None when there is no trend to show. A row
    that went through a DataFrame (main.py) carries a float (5.0) or NaN for "no trend"."""
    try:
        years = float(row.get('TrendYears'))
    except (TypeError, ValueError):
        return None
    if not years >= 1 or str(row.get('Trend', 'N/A')) in ('N/A', 'nan', 'None'):  # NaN fails >= too
        return None
    return int(min(5, years + 0.5))  # nearest whole year


def _div_pct(row):
    """The dividend yield (%) the engine included in the row's ROIs, or 0 (non-payers, older rows)."""
    try:
        return float(str(row.get('DivYield', '0')).rstrip('%'))
    except (TypeError, ValueError):
        return 0.0


def _bull_bear_roi(row):
    """'47/29': the bull and bear ROIs in whole percent, for the stats box's one Bull/Bear line."""
    try:
        return "/".join(str(round(float(str(row.get(k, '0%')).rstrip('%')))) for k in ('Bull', 'Bear'))
    except (TypeError, ValueError):
        return "N/A"


def _regime_label(row):
    """Uppercase valuation regime for the chart title ('COMPOUNDER', 'CYCLICAL', 'INFLECTION', ...)."""
    from engine.cyclical_roi import format_regime
    return format_regime(row.get('Cycle') if hasattr(row, 'get') else None)


class _SectionsFrame(FancyBboxPatch):
    """The round box around a stat box's section texts (``_boxed_text``), sized around them when drawn like a
    text's own bbox patch, and like it left out of tight_layout."""

    def __init__(self, **kw):
        super().__init__((0, 0), 1, 1, transform=IdentityTransform(),
                         boxstyle=f"round,pad={BOX_PAD},rounding_size={BOX_RADIUS}", **kw)
        self.texts = []
        self.set_in_layout(False)

    def draw(self, renderer):
        if self.texts:
            bb = Bbox.union([t.get_window_extent(renderer) for t in self.texts])
            self.set_bounds(bb.x0, bb.y0, bb.width, bb.height)
            self.set_mutation_scale(renderer.points_to_pixels(self.texts[0].get_fontsize()))
            super().draw(renderer)


def _boxed_text(ax, x, y, text, ha, box, **props):
    """``text`` top-aligned at (x, y) in axes coordinates, framed by a round box (``box``: its patch props).
    A blank line separates sections, SECTION_GAP of a line apart rather than a full line: one text per
    section, each hung below the one before (a text's blank line is as tall as any other)."""
    frame = _SectionsFrame(zorder=props.get('zorder'), clip_on=False, **box)
    ax.add_artist(frame)  # before its texts: drawn under them at the same zorder
    # Sections as far apart as the lines around a blank line SECTION_GAP tall: baselines (1 + SECTION_GAP) line
    # pitches apart. A multi-line text's extent past its outer baselines is a pitch on matplotlib 3.11, not on 3.9.
    renderer = ax.figure.canvas.get_renderer()
    probes = [ax.text(0, 0, "\n".join("x" * n), **props) for n in (2, 3)]
    two, three = (p.get_window_extent(renderer).height for p in probes)
    for p in probes:
        p.remove()
    pitch, outer = three - two, 2 * two - three
    gap = ((1 + SECTION_GAP) * pitch - outer) * 72 / ax.figure.dpi  # points
    sections = text.split("\n\n")
    frame.texts.append(ax.text(x, y, sections[0], transform=ax.transAxes, ha=ha, va='top', **props))
    for s in sections[1:]:
        frame.texts.append(ax.annotate(s, xy=(1 if ha == 'right' else 0, 0), xycoords=frame.texts[-1],
                                       xytext=(0, -gap), textcoords='offset points', ha=ha, va='top', **props))
    return frame.texts


class LynchPinVisualizer:
    def __init__(self, output_dir="tmp"):
        self.output_dir = output_dir
        plt.rcParams.update({
            "figure.facecolor": "#121212",
            "axes.facecolor": "#121212",
            "axes.edgecolor": "#333333",
            "axes.labelcolor": "#E0E0E0",
            "xtick.color": "#B0B0B0",
            "ytick.color": "#B0B0B0",
            "grid.color": "#252525",
            "text.color": "#FFFFFF",
            "font.family": "sans-serif",
            "font.size": 14,          
            "axes.titlesize": 20,      
            "axes.labelsize": 16,
            # Unhinted glyph advances, as on matplotlib < 3.11 (force_autohint with a hinting factor of 8): 3.11
            # snaps every glyph to its TrueType hints, so the same text came out a few pixels narrower and the
            # portal's native renderer (ui/native, which lays text out unhinted) no longer matched these charts.
            "text.hinting": "no_hinting",
        })
        if not os.path.exists(self.output_dir):
            os.makedirs(self.output_dir)

    def _get_benchmark_data(self, source_name):
        """(label, 5Y CAGR %) of the scan's benchmark ETF as a total return: the dividend-adjusted close
        reinvests the dividends, matching the dividend yield in the tickers' ROIs. The S&P 500 is SPY, not
        ^GSPC, a price-only index that leaves its dividend yield out."""
        src = os.path.basename(source_name).lower().replace('.txt', '')
        ticker_sym, label = "SPY", "S&P 500"
        for key, (sym, lbl) in BENCHMARKS.items():
            if key in src:
                ticker_sym, label = sym, lbl
                break

        for sym, lbl in dict.fromkeys([(ticker_sym, label), ("SPY", "S&P 500")]):
            try:
                data = yf.download(sym, period="5y", progress=False, auto_adjust=True)
                if data.empty: continue
                prices = data['Adj Close'] if 'Adj Close' in data.columns else data['Close']
                if hasattr(prices, 'columns'): prices = prices.iloc[:, 0]
                prices = prices.dropna()
                if len(prices) < 2: continue
                years = (prices.index[-1] - prices.index[0]).days / 365.25
                cagr = ((float(prices.iloc[-1]) / float(prices.iloc[0])) ** (1 / years) - 1) * 100
                return f"{lbl} ({years:.1f}Y)", float(cagr)
            except Exception: continue
        return "S&P 500", 10

    def plot_comparative_benchmark(self, df, source_name, drops=None, sell_off=None):
        """The scan's first chart: each pick's projected 5Y ROI going up, next to the index's own 5Y return, and
        how far it is below its all-time high going down (``drops``, {symbol: %}, price_high.drops_from_high; a
        symbol without one gets no lower bar, and main.py sends them only in correction mode). The badges carry the PEG, and its distance from its own mean.
        Each bar glows: a halo around it, and white light towards its end (the lower end on a drop).
        When ``sell_off`` is set (correction mode: index 10%+ below its high), the title and footer note the
        50/50 ranking by PEG SD and drop from ATH."""
        drops = drops or {}
        index_label, index_return = self._get_benchmark_data(source_name)
        index_sym = next((sym for sym, lbl in BENCHMARKS.values() if index_label.startswith(lbl)), None)

        # label (the index's years on a second line), ROI, drop, badges
        bars = [('\n('.join(index_label.rsplit(' (', 1)), index_return, drops.get(index_sym), None, None)]
        for _, row in df.iterrows():
            sym = row['Ticker'].replace('*', '')
            bars.append((sym, float(row['Base'].replace('%', '')), drops.get(sym),
                         f"PEG {row['PEG']:.2f}", f"{row['Dev_SD']:+.1f} SD"))
        has_drops = any(drop is not None for _, _, drop, _, _ in bars)
        correction = sell_off is not None

        sky_blue, grey, red = '#5D9CEC', '#444444', '#FF4B2B'
        white, background = '#FFFFFF', '#121212'
        fig, ax = plt.subplots(figsize=(12, 7.6))
        ax.set_facecolor(background)

        top = max(max(roi for _, roi, _, _, _ in bars), index_return, 1.0)
        low = min([drop for _, _, drop, _, _ in bars if drop is not None] + [0.0])
        span = (top - low) * 1.17          # the y axis, with room for the numbers above and below the bars
        label_gap, badge_height = span * 0.013, span * 0.06
        bar_width, corner = 0.72, 0.12
        aspect = span / 9                  # makes the corners round: y runs over far more units than x
        y_top, y_bot = top + span * 0.075, (low - span * 0.075 if has_drops else 0.0)

        shine = np.ones((64, 1, 4))        # white, its opacity rising from 0 to 0.6 along the bar
        shine[:, 0, 3] = 0.6 * np.linspace(0, 1, 64) ** 2.4

        def draw_bar(x, value, color, badge):
            """A rounded bar from 0 to ``value`` with its number at the end and the badge inside, or past the
            number when the bar is too short to hold it."""
            nonlocal y_top, y_bot
            up = color != red
            height = max(value, 0) if up else -value  # a negative ROI is only its number: down is the drop
            glow = sky_blue if up else red            # the index's grey bar glows blue as well
            if height > span * 0.002:
                shape = dict(xy=(x - bar_width / 2, min(0, value)), width=bar_width, height=height,
                             mutation_aspect=aspect,
                             boxstyle=f'round,pad=0,rounding_size={min(corner, height / (2.1 * aspect))}')
                for width, alpha in ((13, 0.10), (8, 0.16)):  # a soft halo around the bar
                    ax.add_patch(FancyBboxPatch(**shape, facecolor='none', edgecolor=glow, linewidth=width,
                                                alpha=alpha, zorder=1))
                bar = ax.add_patch(FancyBboxPatch(**shape, facecolor=color, edgecolor=white, linewidth=2,
                                                  alpha=0.93, zorder=2))
                # White light over the last 30% of the bar, brightest at its end
                light = ax.imshow(shine if up else shine[::-1], aspect='auto', origin='lower', zorder=3,
                                  interpolation='bilinear',
                                  extent=(x - bar_width / 2, x + bar_width / 2, *sorted((value * 0.7, value))))
                light.set_clip_path(bar)
            sign = 1 if up else -1
            end = max(value, 0) if up else value
            ax.text(x, end + sign * label_gap, f'{value:.1f}%' if up else f'{round(value)}%', ha='center',
                    va='bottom' if up else 'top', color=white, fontweight='black', fontsize=14.5, zorder=6,
                    path_effects=[withStroke(linewidth=5, foreground=background)])  # the index line stays off it
            if badge:
                inside = abs(end) > badge_height * 1.3
                by = end * 0.45 if inside else end + sign * (span * 0.05 + badge_height * 0.6)
                ax.text(x, by, badge,
                        ha='center', va='center', color=white, fontsize=9.5, fontweight='black', zorder=10,
                        bbox=dict(facecolor=background, edgecolor=white, boxstyle='round,pad=0.38', linewidth=1.6,
                                  path_effects=[withStroke(linewidth=9, foreground=glow,  # fainter on the dark
                                                           alpha=0.45 if inside else 0.18)]))
                if not inside:  # keep outside badges inside the plot frame
                    if up:
                        y_top = max(y_top, by + badge_height * 0.75)
                    else:
                        y_bot = min(y_bot, by - badge_height * 0.75)

        for x, (_, roi, drop, peg, dev) in enumerate(bars):
            draw_bar(x, roi, sky_blue if x else grey, peg)
            if drop is not None:
                draw_bar(x, drop, red, dev)

        right = len(bars) - 0.5
        ax.axhline(0, color=white, lw=2.2, zorder=4)
        ax.plot([-0.5, right], [index_return] * 2, color=red, linestyle='--', lw=2.5, zorder=5)
        ax.text(right + 0.05, index_return, 'INDEX\nFLOOR', color=red, fontweight='black', fontsize=11,
                ha='left', va='center', zorder=6)

        ax.set_xlim(-0.5, right + 0.069 * len(bars))
        ax.set_ylim(y_bot, y_top)
        ax.set_xticks(range(len(bars)))
        ax.set_xticklabels([b[0] for b in bars], fontweight='bold', color='#E0E0E0', fontsize=13)
        ax.tick_params(axis='x', length=0, pad=8)
        ax.set_yticks([])
        for spine in ax.spines.values():
            spine.set_visible(False)

        title = ('PROJECTED 5Y ROI vs DROP FROM ALL-TIME HIGH' if has_drops
                 else '5Y INDEX RETURN vs PROJECTED 5Y BASE CASE ROI')
        fig.text(0.03, 0.945, title, fontsize=20, fontweight='bold', color=sky_blue)
        if correction:
            fig.text(0.98, 0.953, 'CORRECTION MODE', fontsize=11.5, fontweight='black', color=white,
                     ha='right', va='center',
                     bbox=dict(facecolor=red, edgecolor=white, boxstyle='round,pad=0.34', linewidth=1.5))
        # ROI is a yearly rate, the drop a total: the legend says which is which
        legend = [(sky_blue, 'Projected ROI, % per year (base case)'), (grey, 'Index return, % per year')]
        if has_drops:
            legend.append((red, 'Below all-time high, % today'))
            fig.text(0.98, 0.014, "SD: how far today's PEG is from the stock's own 5Y mean", fontsize=10.5,
                     color='#9A9A9A', ha='right')
        if correction:
            fig.text(0.03, 0.014, "Correction mode: ranked 50/50 by PEG SD and drop from ATH", fontsize=10.5,
                     color='#D8D8D8', ha='left')
        fig.legend(handles=[Patch(facecolor=c, edgecolor=white, label=text) for c, text in legend],
                   loc='upper left', bbox_to_anchor=(0.022, 0.935), ncol=3, frameon=False, fontsize=12,
                   labelcolor='#E0E0E0', handlelength=1.4, columnspacing=1.6)
        fig.subplots_adjust(left=0.03, right=0.98, top=0.87, bottom=0.1)

        path = os.path.join(self.output_dir, "benchmark_comparison.png")
        fig.savefig(path, dpi=300, facecolor=background)
        plt.close(fig)
        return path

    def plot_ticker_distribution(self, row, grade_result=None, bs_result=None, tech_result=None, edge_result=None):
        ticker = row['Ticker'].replace('*', '')
        current_peg, mean_peg, z_score = row['PEG'], row['Mean'], row['Dev_SD']
        
        sd = abs((current_peg - mean_peg) / z_score) if z_score != 0 else 0.5
        # PEG and Mean are rounded to 2 decimals, so a tiny deviation (e.g. PEG 0.40, Mean 0.40,
        # Dev 0.02 SD) recovers sd = 0 and the normal pdf turns all-NaN
        if not np.isfinite(sd) or sd <= 0:
            sd = 0.5
        x = np.linspace(mean_peg - 4 * sd, mean_peg + 4 * sd, 500)
        y = stats.norm.pdf(x, mean_peg, sd)

        fig, ax = plt.subplots(figsize=(12, 7))

        # Final Vibrant Palette
        sky_blue = '#5D9CEC'
        pure_white = '#FFFFFF'
        y_max = np.max(y)

        # 1. BRIGHT BASE FILL: Increased alpha to 0.45 for maximum blue "pop"
        ax.fill_between(x, 0, y, color=sky_blue, alpha=0.45, zorder=1)

        # 2. ULTRA-TRANSPARENT TOP GLOW: Higher exponent (4.0) makes it more localized to the peak
        for level in np.linspace(0, y_max, 100):
            # The higher the exponent, the more the white is restricted to the top
            intensity = (level / y_max) ** 4.0 
            ax.fill_between(x, level, y, where=(y > level), 
                            color=pure_white, alpha=intensity * 0.05, zorder=2)

        # 3. GLOWING WHITE VERTICAL SD LINES
        for i in range(-3, 4):
            x_pos = mean_peg + i * sd
            line_h = stats.norm.pdf(x_pos, mean_peg, sd)
            # Sharp Core
            ax.vlines(x_pos, 0, line_h, color=pure_white, linestyle='-', lw=1.2, alpha=0.5, zorder=3)
            # Subtle glow to match the airy feel
            ax.vlines(x_pos, 0, line_h, color=pure_white, linestyle='-', lw=6, alpha=0.05, zorder=3)

        # 4. BOLD GLOWING WHITE BELL CURVE
        ax.plot(x, y, color=pure_white, lw=4, zorder=6) 
        ax.plot(x, y, color=pure_white, lw=12, alpha=0.15, zorder=5) # Clean White Glow
        ax.plot(x, y, color=sky_blue, lw=22, alpha=0.12, zorder=4) # Bright Blue Glow

        # 5. Red Marker (Current Position)
        marker_h = stats.norm.pdf(current_peg, mean_peg, sd)
        ax.vlines(current_peg, 0, marker_h, color='#FF4B2B', linestyle='--', lw=2.5, zorder=7)
        ax.scatter([current_peg], [marker_h], color='#FF4B2B', s=180, zorder=9, edgecolor='white', lw=2)

        ax.text(current_peg, marker_h * 1.12, f' {z_score} SD ',
                 color='white', fontweight='bold', fontsize=14, zorder=10, ha='center',
                 bbox=dict(facecolor='#FF4B2B', edgecolor='none', boxstyle='round,pad=0.4'))

        # Header & Labels
        ax.set_title(f'{ticker} VALUATION ({_regime_label(row)})', loc='left',
                     fontsize=20, fontweight='bold', color=sky_blue, pad=35)
        
        box_style = dict(facecolor='#1A1A1A', edgecolor='#333333', alpha=0.9)

        # Stats box (left) — valuation + technicals, 24 characters wide (the "(fwd)" growth label);
        # the trailing EPS trend line is left out for rows from before it (and when there is no EPS)
        stats_text = (
            f"Ticker:     {ticker:>12}\n"
            f"------------------------\n"
            f"- PE:       {row.get('PE', 0):>12.1f}\n"
            f"- Fwd PE:   {row.get('FwdPE', 0):>12.1f}\n"
            f"- 2YFwd PE: {row.get('2YFwd', 0):>12.1f}\n"
            f"- PEG:      {current_peg:>12.2f}\n"
            f"- 5Y Growth (fwd):{row.get('5YGrowth', '0%'):>6}\n"
            + (f"- {_trend_years(row)}Y Trend (trl):{row['Trend']:>7}\n" if _trend_years(row) else "")
            + (f"- Div Yield:{row['DivYield']:>12}\n" if _div_pct(row) else "") +  # included in the ROIs
            f"- Base ROI: {row.get('Base', '0%'):>12}\n"
            f"- Bull/Bear ROI %:{_bull_bear_roi(row):>6}"  # one line, like the 6M edge's
        )
        if tech_result:
            stats_text += (
                f"\n\n"
                f"Technicals: {tech_result['signal']:>12}\n"
                f"------------------------\n"
                f"- RSI:{int(tech_result['rsi'])}|SMA200:{tech_result['price_vs_sma200']:>+7.0f}%"
            )
            zone = tech_result.get('accumulation_zone')
            if zone:
                lo, hi = int(zone[0]), int(zone[1])
                accum_val = "$" + str(lo) + "-$" + str(hi)
                stats_text += f"\n- ACCUM: {accum_val:>15}"
        if edge_result:
            # 6M bull / bear edge on one line
            edge = f"{edge_result['bull_acc']:.0f}/{edge_result['bear_acc']:.0f}"
            stats_text += f"\n- Bull/Bear %:{edge:>10}"
        _boxed_text(ax, 0.012, 1.045, stats_text, 'left', box_style, fontsize=16, color='#E0E0E0',
                    family='monospace', zorder=9, fontweight='bold', parse_math=False)

        # Income grade + Credit rating (single box, right side)
        right_lines = []
        if grade_result:
            sig_map = {'\U0001f7e2': '\u2713', '\U0001f535': '~', '\U0001f534': '\u2717', '\u26aa': ' '}
            right_lines.append(f"Income Grade:{grade_result['grade']:>8}")
            right_lines.append("---------------------")
            for label, growth, sig in grade_result['items']:
                if growth is not None:
                    marker = sig_map.get(sig, ' ')
                    right_lines.append(f"{marker} {label:<12} {growth*100:>+5.0f}%")

        if bs_result:
            if right_lines:
                right_lines.append("")
            right_lines.append(f"Credit Rating:{bs_result['rating']:>7}")
            right_lines.append("---------------------")
            for label, val in bs_result['metrics']:
                if val is not None:
                    fmt = f"{val:.1f}" if abs(val) < 100 else f"{val:.0f}"
                    right_lines.append(f"  {label:<10} {fmt:>8}")
                else:
                    right_lines.append(f"  {label:<10} {'N/A':>8}")

        if right_lines:
            _boxed_text(ax, 0.988, 1.098, "\n".join(right_lines), 'right', box_style, fontsize=16,
                        color='#E0E0E0', family='monospace', zorder=9, fontweight='bold')

        ax.set_xlabel('PEG RATIO', fontweight='bold', fontsize=14, alpha=0.7)
        ax.set_yticks([])
        for spine in ['top', 'right', 'left']: ax.spines[spine].set_visible(False)

        plt.tight_layout(pad=0.54)
        path = os.path.join(self.output_dir, f"{ticker}_valuation.png")
        plt.savefig(path, dpi=300, facecolor='#121212')
        plt.close()
        return path

    # Any position too thin to carry its label on the wedge is folded into "Other".
    _PIE_MIN_SLICE = 0.035

    def _pie_slices(self, weights):
        """Collapses positions below ``_PIE_MIN_SLICE`` into a single 'Other (n)' slice.

        Every remaining slice is wide enough to be labelled on the wedge itself,
        so no labels ever need to spill outside the donut.
        """
        items = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)
        keep = [(t, w) for t, w in items if w >= self._PIE_MIN_SLICE]
        small = [(t, w) for t, w in items if w < self._PIE_MIN_SLICE]
        if len(small) == 1:
            # A lone small position is clearer named than hidden behind "Other"
            keep.append(small[0])
        elif small:
            keep.append((f"Other ({len(small)})", sum(w for _, w in small)))
        return keep

    def slice_label(self, label, w):
        """A wedge's label: "TICKER\\n12.3%" on the ring, "TICKER 2.1%" just outside it for a thin slice."""
        return f"{label}\n{w * 100:.1f}%" if w >= self._PIE_MIN_SLICE else f"{label} {w * 100:.1f}%"

    def portfolio_text(self, weights, wm, benchmark_returns):
        """Every string ``plot_portfolio`` draws apart from the wedge labels (the portal's native renderer,
        ui/fastchart.py, draws the same ones): title, centre PEG, SD badge (None without a deviation) and the
        two boxes."""
        def fmt(v, spec, suffix=''):
            return (format(v, spec) + suffix) if v is not None else 'N/A'

        peg, dev = wm.get('PEG'), wm.get('Dev_SD')
        # Stats box (right, top) — mirrors the per-ticker box, "Portfolio:" instead of "Ticker:"
        n_pos = len(weights)
        stats_text = (
            f"Portfolio:{(str(n_pos) + ' positions'):>13}\n"
            f"-----------------------\n"
            f"- W. PE:       {fmt(wm.get('PE'), '.1f'):>8}\n"
            f"- W. Fwd PE:   {fmt(wm.get('FwdPE'), '.1f'):>8}\n"
            f"- W. 2YFwd PE: {fmt(wm.get('2YFwd'), '.1f'):>8}\n"
            f"- W. PEG:      {fmt(wm.get('PEG'), '.2f'):>8}\n"
            f"- Median PEG:  {fmt(wm.get('MedianPEG'), '.2f'):>8}\n"
            f"- W. 5Y Growth:{fmt(wm.get('Growth'), '.1f', '%'):>8}\n"  # forward: the consensus EPS estimate
            f"- W. 5Y Trend: {fmt(wm.get('Trend'), '.1f', '%'):>8}\n"   # trailing: reported EPS
            f"- W. Bull ROI: {fmt(wm.get('Bull'), '.1f', '%'):>8}\n"
            f"- W. Base ROI: {fmt(wm.get('Base'), '.1f', '%'):>8}\n"
            f"- W. Bear ROI: {fmt(wm.get('Bear'), '.1f', '%'):>8}"
        )

        # Quality + benchmark box (right, lower)
        base = wm.get('Base')
        q_lines = [
            f"Quality (weighted)",
            f"-----------------------",
            f"- Income Grade: {wm.get('IncomeGrade', 'N/A'):>7}",
            f"- Credit Rating:{wm.get('CreditRating', 'NR'):>7}",
            "",
            f"5Y Index Return vs Base",
            f"-----------------------",
        ]
        for lbl, cagr in benchmark_returns:
            short = lbl.split(' (')[0]
            q_lines.append(f"- {short:<10}{cagr:>10.1f}%")
        q_lines.append(f"- {'Portfolio':<10}{fmt(base, '.1f', '%'):>11}")
        return {'title': 'PORTFOLIO X-RAY: WEIGHT & WEIGHTED GARP METRICS',
                'peg': f"{peg:.2f}" if peg is not None else "N/A",
                'badge': f" {dev:+.2f} SD " if dev is not None else None,
                'stats_box': stats_text, 'quality_box': "\n".join(q_lines)}

    def plot_portfolio(self, weights, wm, benchmark_returns=None, filename="portfolio_allocation.png"):
        """Portfolio X-ray: market-value weight donut + weighted GARP stats.

        Args:
            weights: ticker → weight (fractions summing to ~1). No $ values.
            wm: output of ``engine.portfolio.weighted_metrics``.
            benchmark_returns: optional ``[(label, cagr_pct), ...]``; when
                None, QQQ and S&P 500 5Y CAGRs are fetched via yfinance.
            filename: the PNG's name in ``output_dir``.
        """
        if benchmark_returns is None:
            benchmark_returns = [self._get_benchmark_data("qqq"), self._get_benchmark_data("spy")]

        from matplotlib.colors import to_rgba
        from matplotlib.patches import Wedge

        # Same palette as the benchmark bars / bell curve
        sky_blue = '#5D9CEC'
        pure_white = '#FFFFFF'
        ring_width = 0.42
        r_in = 1.0 - ring_width

        # Fixed 7in height like the other charts; the width is whatever the content
        # needs (donut + boxes + equal outer margins), so there is no dead space.
        # Because the image ends up narrower than the 12in canvas of the other
        # charts, every font is scaled by ``s = width / 12`` so that, displayed at
        # the same width (e.g. in an X thread), titles and box text look the same
        # size as on the benchmark / per-ticker charts.
        # Created at the output dpi: multi-line text is laid out with dpi-rounded
        # line heights, so measuring at 100 dpi and saving at 300 would misplace
        # the boxes by up to a line.
        H, MARGIN, GAP = 7.0, 0.15, 0.45       # inches: canvas height, outer margin, donut→box gap
        fig = plt.figure(figsize=(12, H), dpi=300)
        ax = fig.add_axes([0.0, 0.0, 0.5, 0.5])  # donut; positioned once the layout is known

        txt = self.portfolio_text(weights, wm, benchmark_returns)
        slices = self._pie_slices(weights)
        labels = [t for t, _ in slices]
        vals = [w for _, w in slices]

        # One hue (sky blue) fading towards the dark background, so the largest
        # positions "pop" brightest — mirrors the bar chart's blue-on-dark look.
        n = len(vals)
        alphas = np.linspace(0.95, 0.40, n) if n > 1 else [0.95]
        colors = [to_rgba(sky_blue, alpha=a) for a in alphas]

        # 1. GLOWING RING: sharp white edges + soft blue/white halo on both rims
        for radius in (1.0, r_in):
            ax.add_patch(plt.Circle((0, 0), radius, fill=False, edgecolor=sky_blue,
                                    lw=22, alpha=0.12, zorder=1))
            ax.add_patch(plt.Circle((0, 0), radius, fill=False, edgecolor=pure_white,
                                    lw=12, alpha=0.15, zorder=2))

        wedges, _ = ax.pie(vals, startangle=90, counterclock=False, colors=colors,
                           wedgeprops=dict(width=ring_width, edgecolor=pure_white,
                                           linewidth=2.5, zorder=3))

        # 2. AIRY WHITE GLOW on the outer rim (same top-down fade as the bars)
        glow_start = r_in + ring_width * 0.7
        for level in np.linspace(glow_start, 1.0, 20, endpoint=False):
            intensity = ((level - glow_start) / (1.0 - glow_start)) ** 2.0
            ax.add_patch(Wedge((0, 0), 1.0, 0, 360, width=1.0 - level, facecolor=pure_white,
                               edgecolor='none', alpha=intensity * 0.15, zorder=4))

        # 3. LABELS: "TICKER  12%" on each wedge. Slices are pre-grouped so all are
        # wide enough, except possibly a lone small position / thin "Other" —
        # those get a compact label just outside the ring.
        scaled = []  # (text artist, base fontsize) — rescaled once ``s`` is known
        for wedge, lbl, w in zip(wedges, labels, vals):
            ang = np.deg2rad((wedge.theta1 + wedge.theta2) / 2)
            r = r_in + ring_width / 2
            x, y = r * np.cos(ang), r * np.sin(ang)
            if w >= self._PIE_MIN_SLICE:
                fs = 12 if w >= 0.08 else 10
                t = ax.text(x, y, self.slice_label(lbl, w), ha='center', va='center',
                            fontsize=fs, fontweight='bold', color=pure_white, zorder=5)
            else:
                fs = 9
                t = ax.text(1.14 * np.cos(ang), 1.14 * np.sin(ang), self.slice_label(lbl, w),
                            ha='center', va='center', fontsize=fs, color='#B0B0B0', zorder=5)
            scaled.append((t, fs))

        # 4. CENTER: headline weighted PEG vs historical mean (badge styled like
        # the per-ticker SD marker)
        peg = wm.get('PEG')
        dev = wm.get('Dev_SD')
        scaled.append((ax.text(0, 0.12, txt['peg'],
                               ha='center', va='center', fontsize=30, fontweight='black',
                               color=pure_white), 30))
        scaled.append((ax.text(0, -0.16, "WEIGHTED PEG", ha='center', va='center',
                               fontsize=11, fontweight='bold', color='#B0B0B0'), 11))
        if dev is not None:
            scaled.append((ax.text(0, -0.38, txt['badge'], ha='center', va='center',
                                   fontsize=14, fontweight='bold', color=pure_white, zorder=10,
                                   bbox=dict(facecolor='#FF4B2B' if dev > 0 else '#2ECC71',
                                             edgecolor='none', boxstyle='round,pad=0.4')), 14))
        # Halo (lw 22pt) reaches r≈1.05; the axes frame is the ring's visible extent
        R_AX = 1.06
        ax.set_xlim(-R_AX, R_AX)
        ax.set_ylim(-R_AX, R_AX)
        ax.set_aspect('equal')
        ax.axis('off')

        box_style = dict(facecolor='#1A1A1A', edgecolor='#333333', boxstyle='round,pad=0.9', alpha=0.9)
        stats_text, quality_text = txt['stats_box'], txt['quality_box']

        title = fig.text(0, 0, txt['title'],
                         fontweight='bold', color=sky_blue, va='top')
        top_box = fig.text(0, 0, stats_text, color='#E0E0E0', family='monospace', ha='right',
                           va='top', multialignment='left', bbox=box_style, fontweight='bold')
        low_box = fig.text(0, 0, quality_text, color='#E0E0E0', family='monospace', ha='right',
                           va='bottom', multialignment='left', bbox=box_style, fontweight='bold')

        renderer = fig.canvas.get_renderer()
        dpi = fig.dpi

        def _extent_in(artist):
            """(x0, y0, x1, y1) of the artist's frame in inches, at its current position."""
            patch = artist.get_bbox_patch()
            bb = patch.get_window_extent(renderer) if patch else artist.get_window_extent(renderer)
            return bb.x0 / dpi, bb.y0 / dpi, bb.x1 / dpi, bb.y1 / dpi

        # Layout (inches). The right-hand boxes fill the span between the title's
        # bottom and the ring's bottom: lower box stands on the ring's bottom edge,
        # gap title→upper box == gap upper→lower box. Their font steps down (from
        # the per-ticker chart's 16pt) only if they can't fit. The canvas width
        # follows from the box width, and the font scale ``s`` from the width —
        # iterate the two until they agree.
        s = 1.0
        for _ in range(6):
            title.set_fontsize(20 * s)
            fig.canvas.draw()
            _, t_y0, _, t_y1 = _extent_in(title)
            title_h = t_y1 - t_y0
            ring_top = H - MARGIN - title_h - 0.1       # 0.1in breathing room under the title
            ring_bottom = MARGIN
            D = ring_top - ring_bottom                  # visible donut diameter (axes size)
            for fs in (16, 15, 14, 13, 12, 11):
                top_box.set_fontsize(fs * s)
                low_box.set_fontsize(fs * s)
                fig.canvas.draw()
                tb = _extent_in(top_box)
                lb = _extent_in(low_box)
                box_gap = ((H - MARGIN - title_h) - ring_bottom
                           - (tb[3] - tb[1]) - (lb[3] - lb[1])) / 2.0
                if box_gap >= 0.1 or fs == 11:
                    break
            B = max(tb[2] - tb[0], lb[2] - lb[0])
            W = MARGIN + D + GAP + B + MARGIN
            s_new = W / 12.0
            if abs(s_new - s) < 0.005:
                break
            s = s_new

        for t, base_fs in scaled:
            t.set_fontsize(base_fs * s)

        fig.set_size_inches(W, H)
        ax.set_position([MARGIN / W, ring_bottom / H, D / W, D / H])
        title.set_position((MARGIN / W, (H - MARGIN) / H))

        # Boxes: right-aligned to the margin; shift so the frame (not just the
        # text) lands on the target edges. Frame offsets from the text anchor are
        # size-invariant, so measure once at the origin.
        fig.canvas.draw()
        title_bottom = _extent_in(title)[1]
        for box, target_y, edge in ((top_box, title_bottom - box_gap, 3), (low_box, ring_bottom, 1)):
            box.set_position((0, 0))
            fig.canvas.draw()
            e = _extent_in(box)
            box.set_position(((W - MARGIN - e[2]) / W, (target_y - e[edge]) / H))

        path = os.path.join(self.output_dir, filename)
        plt.savefig(path, dpi=300, facecolor='#121212')
        plt.close(fig)
        return path
