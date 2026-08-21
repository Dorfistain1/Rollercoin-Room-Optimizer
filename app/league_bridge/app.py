"""
app.py — single-window GUI for the league bridge tool.

Usage:
    python app/league_bridge/app.py

One window: pick coins (checkboxes preload your last selection from
data/coin_selection.json, and re-save on every change so future launches
start pre-checked instead of from scratch), enter your current power, hit
Search. The headless-browser search runs on a background thread so the
window stays responsive; progress prints into the log box as it goes.

When it finishes, a bar chart is drawn: 0% is your current earnings at every
selected coin, each coin gets one column showing its % change at a given
power point. Bars are green at/above the baseline, red below it, gray if the
coin isn't mineable at that power at all, amber if it's confirmed to never
recover (it vanishes for good before it would have caught back up — trying
harder wouldn't help) — labeled with the coin's new monthly value and the
+/- change from baseline.

Every query the search makes already returns every coin's figure for free,
so each bridge found along the way — not just the final combined target —
is kept as a "page" you can flip through with Prev/Next, without re-running
anything. Browsing starts at the first bridge found; the last page is the
highest of the individual per-coin bridge powers — the point where every
selected coin is at/above its own baseline *individually*, after the search
has already tried extending anyone who dipped negative there. Its label
says "all bridged" only if that fully succeeded; otherwise "best effort",
and any coin still red or amber there gets flipped back to for its own
optimistic, isolated bridge page instead.
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, str(Path(__file__).parent))
from rc_calculator_client import COINS, GAME_TOKENS, ALL_TICKERS, RollerCoinCalcClient, format_value
from search import run_full

DATA_DIR = Path(__file__).parent.parent.parent / "data"
SELECTION_JSON = DATA_DIR / "coin_selection.json"
OUTPUT_JSON = DATA_DIR / "league_bridge.json"

# Multiplier to convert an entered value in this unit to Th/s (project-wide base unit).
POWER_UNITS = {"Gh": 1e-3, "Th": 1.0, "Ph": 1e3, "Eh": 1e6, "Zh": 1e9}


def _load_selection() -> set[str]:
    if SELECTION_JSON.exists():
        try:
            return set(json.loads(SELECTION_JSON.read_text(encoding="utf-8")))
        except Exception:
            pass
    return set(ALL_TICKERS)  # first ever launch: default to all checked


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("RollerCoin — League Bridge")
        root.geometry("980x760")

        self._queue: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._report: dict | None = None
        self._page_idx: int = 0

        existing = _load_selection()

        # ── top controls ────────────────────────────────────────────────
        top = tk.Frame(root, padx=10, pady=8)
        top.pack(fill=tk.X)

        tk.Label(top, text="Current power:", font=("Arial", 10, "bold")).grid(
            row=0, column=0, sticky=tk.W
        )
        self.power_var = tk.StringVar()
        tk.Entry(top, textvariable=self.power_var, width=14).grid(
            row=0, column=1, sticky=tk.W, padx=(4, 4)
        )

        self.unit_var = tk.StringVar(value="Th")
        tk.OptionMenu(top, self.unit_var, *POWER_UNITS.keys()).grid(
            row=0, column=2, sticky=tk.W, padx=(0, 20)
        )

        self.search_btn = tk.Button(
            top, text="Search", bg="#27ae60", fg="white", font=("Arial", 10, "bold"),
            padx=14, command=self._start_search,
        )
        self.search_btn.grid(row=0, column=3, sticky=tk.W)

        self.status_var = tk.StringVar(value="Pick coins below, enter power, then Search.")
        tk.Label(top, textvariable=self.status_var, fg="#555", anchor=tk.W).grid(
            row=1, column=0, columnspan=4, sticky=tk.EW, pady=(6, 0)
        )

        # ── coin checkboxes ─────────────────────────────────────────────
        coin_frame = tk.LabelFrame(root, text="Coins", padx=10, pady=8)
        coin_frame.pack(fill=tk.X, padx=10)

        self.coin_vars: dict[str, tk.BooleanVar] = {}
        cols = 6

        tk.Label(coin_frame, text="Cryptocurrencies", font=("Arial", 8, "bold"), fg="#888").grid(
            row=0, column=0, columnspan=cols, sticky=tk.W
        )
        for i, coin in enumerate(COINS):
            var = tk.BooleanVar(value=coin in existing)
            var.trace_add("write", lambda *_: self._save_selection())
            self.coin_vars[coin] = var
            tk.Checkbutton(coin_frame, text=coin, variable=var, font=("Arial", 10)).grid(
                row=1 + i // cols, column=i % cols, sticky=tk.W, padx=6, pady=2
            )

        crypto_rows = 1 + (len(COINS) + cols - 1) // cols
        tk.Label(coin_frame, text="Game tokens", font=("Arial", 8, "bold"), fg="#888").grid(
            row=crypto_rows, column=0, columnspan=cols, sticky=tk.W, pady=(6, 0)
        )
        for i, coin in enumerate(GAME_TOKENS):
            var = tk.BooleanVar(value=coin in existing)
            var.trace_add("write", lambda *_: self._save_selection())
            self.coin_vars[coin] = var
            tk.Checkbutton(coin_frame, text=coin, variable=var, font=("Arial", 10)).grid(
                row=crypto_rows + 1 + i // cols, column=i % cols, sticky=tk.W, padx=6, pady=2
            )

        # ── log box ──────────────────────────────────────────────────────
        log_frame = tk.Frame(root, padx=10)
        log_frame.pack(fill=tk.X, pady=(6, 0))
        self.log = tk.Text(log_frame, height=7, font=("Consolas", 9), state=tk.DISABLED, bg="#f6f6f6")
        self.log.pack(fill=tk.X)

        # ── page navigation ─────────────────────────────────────────────
        nav = tk.Frame(root, padx=10)
        nav.pack(fill=tk.X, pady=(6, 0))
        self.prev_btn = tk.Button(nav, text="< Prev", width=8, command=self._prev_page, state=tk.DISABLED)
        self.prev_btn.pack(side=tk.LEFT)
        self.next_btn = tk.Button(nav, text="Next >", width=8, command=self._next_page, state=tk.DISABLED)
        self.next_btn.pack(side=tk.LEFT, padx=(4, 10))
        self.page_var = tk.StringVar(value="Run a search to browse power/league pages.")
        tk.Label(nav, textvariable=self.page_var, font=("Arial", 10, "bold")).pack(side=tk.LEFT)

        # ── chart ────────────────────────────────────────────────────────
        chart_frame = tk.Frame(root, padx=10, pady=10)
        chart_frame.pack(fill=tk.BOTH, expand=True)
        self.fig = Figure(figsize=(9, 4.5), dpi=100)
        self.ax = self.fig.add_subplot(111)
        self._draw_placeholder()
        self.canvas = FigureCanvasTkAgg(self.fig, master=chart_frame)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

        self._save_selection()  # persist defaults even before the user touches anything

    # ── persistence ────────────────────────────────────────────────────
    def _save_selection(self) -> None:
        selected = [c for c in ALL_TICKERS if self.coin_vars[c].get()]
        DATA_DIR.mkdir(exist_ok=True)
        SELECTION_JSON.write_text(json.dumps(selected, indent=2, ensure_ascii=False), encoding="utf-8")

    # ── logging ────────────────────────────────────────────────────────
    def _log(self, msg: str) -> None:
        self.log.config(state=tk.NORMAL)
        self.log.insert(tk.END, msg + "\n")
        self.log.see(tk.END)
        self.log.config(state=tk.DISABLED)

    # ── search ─────────────────────────────────────────────────────────
    def _start_search(self) -> None:
        selected = [c for c in ALL_TICKERS if self.coin_vars[c].get()]
        if not selected:
            self.status_var.set("Pick at least one coin.")
            return
        raw = self.power_var.get().strip().replace(",", ".").replace(" ", "")
        try:
            entered = float(raw)
            if entered <= 0:
                raise ValueError
        except ValueError:
            self.status_var.set("Enter a valid positive power.")
            return
        power = entered * POWER_UNITS[self.unit_var.get()]

        self.search_btn.config(state=tk.DISABLED)
        self.status_var.set("Searching... (a few minutes — the site rate-limits itself to ~1 query/10s)")
        self.log.config(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.config(state=tk.DISABLED)

        self._worker = threading.Thread(target=self._run_worker, args=(power, selected), daemon=True)
        self._worker.start()
        self.root.after(150, self._poll_queue)

    def _run_worker(self, power: float, coins: list[str]) -> None:
        def progress(msg: str) -> None:
            self._queue.put(("log", msg))

        try:
            with RollerCoinCalcClient(headless=True) as client:
                report = run_full(client, power, coins, on_progress=progress)
            DATA_DIR.mkdir(exist_ok=True)
            OUTPUT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            self._queue.put(("done", report))
        except Exception as exc:
            self._queue.put(("error", str(exc)))

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "log":
                    self._log(str(payload))
                elif kind == "done":
                    self._on_done(payload)  # type: ignore[arg-type]
                elif kind == "error":
                    self.status_var.set(f"Error: {payload}")
                    self._log(f"[!] {payload}")
                    self.search_btn.config(state=tk.NORMAL)
        except queue.Empty:
            pass
        if self._worker is not None and self._worker.is_alive():
            self.root.after(150, self._poll_queue)

    def _on_done(self, report: dict) -> None:
        self.search_btn.config(state=tk.NORMAL)
        tp = report["target_power_th"]
        cur = report["current_power_th"]
        self.status_var.set(
            f"Done — shared target {tp:,.1f} Th/s (+{tp - cur:,.1f}), league {report['target_league']}"
        )
        self._report = report
        self._page_idx = 0  # default to the first bridge found
        self._show_page()

    # ── page navigation ──────────────────────────────────────────────────
    def _prev_page(self) -> None:
        if self._page_idx > 0:
            self._page_idx -= 1
            self._show_page()

    def _next_page(self) -> None:
        if self._report and self._page_idx < len(self._report["pages"]) - 1:
            self._page_idx += 1
            self._show_page()

    def _show_page(self) -> None:
        pages = self._report["pages"]
        n = len(pages)
        page = pages[self._page_idx]
        self.prev_btn.config(state=tk.NORMAL if self._page_idx > 0 else tk.DISABLED)
        self.next_btn.config(state=tk.NORMAL if self._page_idx < n - 1 else tk.DISABLED)
        self.page_var.set(
            f"Page {self._page_idx + 1}/{n}: {page['label']}  —  "
            f"{page['power_th']:,.1f} Th/s, {page['league']}"
        )
        self._draw_chart(page)

    # ── chart ──────────────────────────────────────────────────────────
    def _draw_placeholder(self) -> None:
        self.ax.clear()
        self.ax.text(
            0.5, 0.5, "Run a search to see results", ha="center", va="center",
            transform=self.ax.transAxes, color="#999", fontsize=12,
        )
        self.ax.set_xticks([])
        self.ax.set_yticks([])

    def _draw_chart(self, page: dict) -> None:
        report = self._report
        baseline = report["baseline_monthly_usd"]
        pct = page["pct_change"]
        usd = page["monthly_usd"]
        # Coins the search confirmed vanish for good somewhere past this power — no
        # amount of further searching would recover them, so a plain red bar (which
        # reads as "just hasn't caught up yet") would be misleading. Flagged with
        # their own color + explanation instead.
        unreconcilable = set(report.get("unreconcilable_coins") or [])
        selected = report.get("selected_coins") or list(baseline.keys())
        others = [c for c in ALL_TICKERS if c not in selected]
        ordered = list(selected) + others

        self.ax.clear()

        # Selected coins first, then a gap + dashed separator, then the rest.
        xs: list[float] = []
        x = 0.0
        sep_x = None
        for i in range(len(ordered)):
            if i == len(selected) and others:
                sep_x = x - 0.5
                x += 1.0
            xs.append(x)
            x += 1.0

        # A coin can be genuinely absent from a query — not mineable at that power/league
        # (e.g. a game token that stops appearing in higher leagues). That's distinct from
        # "0% change" and gets its own flat gray bar rather than blending into a real result.
        heights = [pct[c] if pct.get(c) is not None else 0.0 for c in ordered]

        def _color_for(coin: str, h: float) -> str:
            if pct.get(coin) is None:
                return "#bdbdbd"
            if h < 0 and coin in unreconcilable:
                return "#e67e22"  # amber: confirmed permanently unbridgeable, not just lagging
            return "#2ecc71" if h >= 0 else "#e74c3c"

        colors = [_color_for(c, h) for c, h in zip(ordered, heights)]
        bars = self.ax.bar(xs, heights, color=colors, width=0.45)

        if sep_x is not None:
            self.ax.axvline(sep_x, color="#aaa", linestyle="--", linewidth=1)

        self.ax.axhline(0, color="#333", linewidth=1)
        self.ax.set_xticks(xs)
        self.ax.set_xticklabels(ordered)
        self.ax.set_ylabel("% change vs current earnings")
        tp = page["power_th"]
        cur = report["current_power_th"]
        self.ax.set_title(f"{page['label']} — At {tp:,.0f} Th/s (+{tp - cur:,.0f} from current) — {page['league']}")

        for bar, coin, h in zip(bars, ordered, heights):
            cx = bar.get_x() + bar.get_width() / 2
            above = h >= 0
            base_val = baseline.get(coin)
            new_val = usd.get(coin)

            if pct.get(coin) is None:
                # Not mineable at this power — could still have been mineable at baseline.
                reason = "not mineable here" if base_val is not None else "no data"
                self.ax.annotate(
                    reason, (cx, 0), xytext=(0, 4), textcoords="offset points",
                    ha="center", va="bottom", fontsize=8, color="#888", style="italic",
                )
                if base_val is not None:
                    self.ax.annotate(
                        f"was {format_value(coin, base_val)}", (cx, 0), xytext=(0, -12),
                        textcoords="offset points", ha="center", va="top", fontsize=7, color="#666",
                    )
                continue

            new_label = format_value(coin, new_val)
            if base_val is not None:
                new_label += f"  ({new_val - base_val:+,.2f})"
            self.ax.annotate(
                new_label, (cx, h), xytext=(0, 4 if above else -4),
                textcoords="offset points", ha="center",
                va="bottom" if above else "top", fontsize=9,
            )
            if not above and coin in unreconcilable:
                self.ax.annotate(
                    "can't recover — vanishes\nbefore returning", (cx, h),
                    xytext=(0, -30), textcoords="offset points", ha="center", va="top",
                    fontsize=7, color="#e67e22", style="italic",
                )

            if base_val is not None:
                self.ax.annotate(
                    f"was {format_value(coin, base_val)}", (cx, 0), xytext=(0, -4 if above else 4),
                    textcoords="offset points", ha="center",
                    va="top" if above else "bottom", fontsize=7, color="#666",
                )

        top = max(heights + [0])
        bottom = min(heights + [0])
        span = (top - bottom) or 1.0
        has_unreconcilable_label = any(
            h < 0 and c in unreconcilable for c, h in zip(ordered, heights)
        )
        bottom_margin = 0.35 if has_unreconcilable_label else 0.2
        self.ax.set_ylim(bottom - span * bottom_margin, top + span * 0.2)

        self.fig.tight_layout()
        self.canvas.draw()


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
