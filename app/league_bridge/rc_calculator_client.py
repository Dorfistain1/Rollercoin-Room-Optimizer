"""
rc_calculator_client.py — Headless-browser client for rollercoincalculator.app.

Drives the public RollerCoin earnings calculator (https://rollercoincalculator.app/en)
with Playwright: enters a power value (Th/s), lets the site's own "Auto" league
detection pick the league tier, and scrapes the resulting per-coin MONTHLY
earnings straight out of the rendered table.

This is not an API — the site has no public API, so this reproduces exactly what
a human would do by hand (type a number, click Fetch, read the table), just
looped programmatically. Used by search.py to search for league-boundary
"bridge" power targets.

The site's Fetch button carries a ~9-10s cooldown to prevent spam — every query()
call blocks until that cooldown clears, so a search session runs slowly (roughly
one query per ~10s) but respects the site's own rate limit rather than hammering it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from playwright.sync_api import sync_playwright, Page, Browser, TimeoutError as PlaywrightTimeoutError

CALCULATOR_URL = "https://rollercoincalculator.app/en"

# The 11 real cryptocurrencies the calculator shows a USD monthly figure for.
COINS = [
    "ALGO", "USDT", "TRX", "LTC", "SOL", "BTC", "BNB", "XRP", "ETH", "POL", "DOGE",
]

# In-game tokens — no USD conversion is shown for these, only a raw monthly
# token amount. % change still works fine without a dollar figure.
GAME_TOKENS = ["RLT", "RST", "HMT"]

ALL_TICKERS = COINS + GAME_TOKENS

_EXTRACT_JS = r"""
(coins) => {
    function textOf(el){ return el.textContent.trim(); }
    const all = Array.from(document.querySelectorAll('body *'));
    const rows = {};
    for (const coin of coins) {
        let candidates = all.filter(el => el.children.length === 0 && textOf(el) === coin);
        if (candidates.length === 0) continue;
        let row = candidates[0];
        for (let i = 0; i < 8; i++) {
            if (!row.parentElement) break;
            row = row.parentElement;
            const txt = textOf(row);
            const dollarCount = (txt.match(/\$/g) || []).length;
            // Game-token rows have no '$' at all — stop once we've climbed past
            // the coin's own ticker enough times (name + daily/weekly/monthly).
            const tickerCount = (txt.match(new RegExp(coin, 'g')) || []).length;
            if (dollarCount >= 3 || tickerCount >= 4) break;
        }
        rows[coin] = textOf(row);
    }
    const leagueBtn = document.querySelector('button[aria-label="League"]');
    return { rows, league: leagueBtn ? textOf(leagueBtn) : null };
}
"""


@dataclass
class CalcResult:
    power_th: float
    league: str
    # $ for crypto coins; raw monthly token amount for game tokens (RLT/RST/HMT).
    monthly_usd: dict[str, float] = field(default_factory=dict)


def _parse_monthly_value(row_text: str, ticker: str) -> float | None:
    """Last MONTHLY-column figure in the row (columns are Daily/Weekly/Monthly, in order).

    Crypto rows show '$x.xx' — use the last one. Game-token rows show no '$',
    just 'x.xx TICKER' three times (daily/weekly/monthly) — use the last one."""
    dollar_amounts = re.findall(r"\$([\d,.]+)", row_text)
    if dollar_amounts:
        return float(dollar_amounts[-1].replace(",", ""))
    native_amounts = re.findall(r"([\d,.]+)\s*" + re.escape(ticker), row_text)
    if native_amounts:
        return float(native_amounts[-1].replace(",", ""))
    return None


def format_value(coin: str, value: float) -> str:
    """Display a coin's monthly figure in its natural unit: $ for crypto, ticker for game tokens."""
    if coin in GAME_TOKENS:
        return f"{value:,.2f} {coin}"
    return f"${value:,.2f}"


class RollerCoinCalcClient:
    """Keeps one headless browser tab open across many query() calls."""

    def __init__(self, headless: bool = True) -> None:
        self._pw = None
        self._browser: Browser | None = None
        self._page: Page | None = None
        self._headless = headless

    def __enter__(self) -> "RollerCoinCalcClient":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=self._headless)
        page = self._browser.new_page(viewport={"width": 1600, "height": 1400})
        self._page = page
        page.goto(CALCULATOR_URL, wait_until="networkidle")
        try:
            page.get_by_role("button", name="Close Ad").click(timeout=3000)
        except Exception:
            pass
        self._dismiss_blocking_modal()
        try:
            page.get_by_role("button", name="USER POWER").click(timeout=5000)
        except PlaywrightTimeoutError:
            # A modal could have appeared in the gap between the dismiss check above
            # and this click — one more try after clearing it again.
            self._dismiss_blocking_modal()
            page.get_by_role("button", name="USER POWER").click()
        page.wait_for_timeout(300)

        section = page.locator("section").filter(has_text="Data Input")
        self._num_input = section.get_by_placeholder("0").first
        self._unit_select = section.locator("select")
        self._unit_select.select_option("Th")
        self._fetch_btn = section.locator("button.fetch-btn")

        # The site's own Auto league detection has a first-fetch race: on a freshly
        # loaded page, the very first Fetch computes its whole table (league AND
        # monthly figures) against the default "Bronze I" state before the
        # detection effect has run — even though the power value itself is read
        # correctly. Every fetch after that first one is correct. Burn one
        # disposable warm-up fetch here so every real query() lands past the race
        # instead of silently reporting the wrong league for the baseline query.
        self._query_once(1.0)

    def _dismiss_toast(self) -> None:
        try:
            toast = self._page.locator("text=updated successfully")
            if toast.count() > 0:
                toast.locator("xpath=..").get_by_role("button").click(timeout=1000)
                toast.wait_for(state="hidden", timeout=2000)
        except Exception:
            pass

    def _dismiss_blocking_modal(self) -> None:
        """Besides the ad, the site occasionally pops up a promo/reward modal —
        e.g. a "you've reached a new league" reward popup, seen firing mid-search
        when the Auto-detected league changes — that covers the page and blocks
        every click behind it. Try the usual ways to close one; cheap no-op if
        nothing's actually open."""
        page = self._page
        try:
            overlay = page.locator(".modal-overlay").first
            if overlay.count() == 0 or not overlay.is_visible():
                return
        except Exception:
            return

        for selector in [
            ".modal-overlay button[aria-label='Close']",
            ".modal-overlay button.close",
            ".modal-overlay [class*='close-button']",
            ".modal-overlay [class*='close']",
        ]:
            try:
                btn = page.locator(selector).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=2000)
                    overlay.wait_for(state="hidden", timeout=3000)
                    return
            except Exception:
                continue

        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            if overlay.count() > 0 and overlay.is_visible():
                box = overlay.bounding_box()
                if box:
                    page.mouse.click(box["x"] + 5, box["y"] + 5)
                    page.wait_for_timeout(300)
        except Exception:
            pass

    def close(self) -> None:
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def query(self, power_th: float, retries: int = 2) -> CalcResult:
        """Set power (Th/s), Fetch, and scrape the resulting table. Blocks on the site's cooldown.

        Transient hiccups happen (a slow Binance price fetch on the site's end, a dropped
        toast) and show up as a Playwright TimeoutError waiting for the "updated
        successfully" toast. Retry a couple of times before giving up — cheap next to the
        ~10s cooldown we already pay per query, and much cheaper than losing a whole
        multi-minute search over one flaky request."""
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                return self._query_once(power_th)
            except PlaywrightTimeoutError as exc:
                last_exc = exc
                try:
                    self._dismiss_toast()
                    self._dismiss_blocking_modal()
                except Exception:
                    pass
                self._page.wait_for_timeout(1500)
        assert last_exc is not None
        raise last_exc

    def _query_once(self, power_th: float) -> CalcResult:
        page = self._page
        self._fetch_btn.wait_for(state="visible")
        page.wait_for_function(
            "el => !el.disabled", arg=self._fetch_btn.element_handle(), timeout=20000
        )

        # A leftover toast from a previous query would satisfy the post-click wait
        # immediately (race), so clear it *before* clicking, not just after. A reward
        # modal can also pop up mid-session (e.g. right after a league change) and
        # block the click entirely — clear that too, before it becomes a timeout.
        self._dismiss_toast()
        self._dismiss_blocking_modal()

        # Clean number string — the site's parser chokes on trailing ".000000" noise.
        power_str = f"{power_th:.6f}".rstrip("0").rstrip(".")
        self._num_input.fill(power_str)
        self._fetch_btn.click()
        page.wait_for_selector("text=updated successfully", timeout=15000)
        # The toast fires ~0.6s into the update, but the League label/table itself
        # lands ~1s after that — give it a safe margin before reading (cheap next
        # to the ~10s Fetch cooldown we already pay between queries anyway).
        page.wait_for_timeout(3000)

        data = page.evaluate(_EXTRACT_JS, ALL_TICKERS)
        self._dismiss_toast()
        league = (data["league"] or "").replace("▼", "").strip()
        monthly = {}
        for coin in ALL_TICKERS:
            row = data["rows"].get(coin)
            val = _parse_monthly_value(row, coin) if row else None
            if val is not None:
                monthly[coin] = val
        return CalcResult(power_th=power_th, league=league, monthly_usd=monthly)
