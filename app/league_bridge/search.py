"""
search.py — Find how much power you need to "bridge the gap" into your next
RollerCoin league(s), per coin.

RollerCoin leagues work like a sawtooth wave: earnings climb steadily as your
power grows, then crossing into a new league resets the competition (total
league power jumps) and your MONTHLY $ earnings drop — often by ~50% — even
though your power just went up. This script drives rollercoincalculator.app
headlessly to find the minimum power, per selected coin, where your monthly
$ earnings climb back to at least what you're making right now. That
recovery point can land in the very next league or, if that league's own top
isn't enough, one or two leagues further up — the search keeps going either way.

Every query already returns EVERY coin's figures at once (not just the one being
searched for), so searching multiple coins doesn't re-walk the same power range
per coin — one shared stream of queries checks all pending coins against every
result, and a coin can resolve as a side effect of probing another's bracket.

Usage:
    python app/league_bridge/search.py

    First run (or whenever you want to change coins) prompts a coin picker
    (select_coins.py). After that just enter your current power in Th/s —
    same unit and same "adjusted effective power" the rest of this project's
    optimizer uses.

Output:
    Prints a bridge-power table (one row per selected coin) to the console
    and saves it to data/league_bridge.json.

Note: relies on rollercoincalculator.app's own ~9-10s Fetch cooldown, so a
search with several coins/leagues to cross can take a few minutes.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Callable

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, str(Path(__file__).parent))
from rc_calculator_client import RollerCoinCalcClient, CalcResult, ALL_TICKERS, format_value

DATA_DIR = Path(__file__).parent.parent.parent / "data"
SELECTION_JSON = DATA_DIR / "coin_selection.json"
OUTPUT_JSON = DATA_DIR / "league_bridge.json"

COARSE_FACTOR = 1.15    # ~15% power step per coarse-walk query
BRACKET_TOLERANCE = 0.0015  # stop refining a coin's bracket once it's this tight (relative)
MAX_LEAGUES = 8         # safety cap: stop searching after crossing this many league boundaries
MAX_QUERIES = 120       # safety cap: absolute query budget for a whole run
MAX_CONSECUTIVE_FAILURES = 3  # give up (gracefully, keeping whatever was already found) after this many failed queries in a row
MAX_RECONCILE_ROUNDS = 6  # safety cap for the "shared target keeps pushing a coin negative again" loop in run_full


def _parse_ph_number(raw: str) -> float | None:
    """Parse a typed Ph/s number; '91,592' = thousands, '91,5' = decimal. (Mirror of optimizer.parse_ph_number.)"""
    raw = raw.strip().lower().replace(" ", "").replace("_", "").replace("'", "")
    raw = raw.removesuffix("ph/s").removesuffix("ph").rstrip("p")
    if not raw:
        return None
    if "," in raw and "." in raw:
        dec = "," if raw.rfind(",") > raw.rfind(".") else "."
        raw = raw.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in raw:
        raw = raw.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", raw) else raw.replace(",", ".")
    return float(raw)


def _prompt_power() -> float:
    print("Enter your CURRENT power in Ph/s (the 'adjusted effective power' the optimizer prints, divided by 1000).")
    while True:
        raw = input("  Power (Ph/s) > ")
        try:
            val = (_parse_ph_number(raw) or 0.0) * 1000.0   # Ph/s -> Th/s (internal unit)
            if val > 0:
                return val
        except ValueError:
            pass
        print("  Enter a positive number.")


def _load_coin_selection() -> list[str]:
    if not SELECTION_JSON.exists():
        print("No coin selection found — opening picker...")
        import select_coins as _sc
        _sc.main()
    selected = json.loads(SELECTION_JSON.read_text(encoding="utf-8"))
    if not selected:
        print("No coins selected — nothing to search.")
        sys.exit(0)
    return selected


def _snapshot_page(label: str, coin: str | None, baseline_usd: dict[str, float], result: CalcResult) -> dict:
    """A full all-coins snapshot at one power point, relative to `baseline_usd`. Every
    query already returns every coin's figure for free, so each bridge found along
    the way (not just the final shared target) can be kept as a browsable "page" —
    no need to re-run the search just to compare a different power/coin combo."""
    monthly = {c: result.monthly_usd.get(c) for c in ALL_TICKERS}
    pct: dict[str, float | None] = {}
    for c in ALL_TICKERS:
        b = baseline_usd.get(c)
        v = monthly.get(c)
        pct[c] = ((v - b) / b * 100) if (b is not None and b != 0 and v is not None) else None
    return {
        "label": label,
        "coin": coin,
        "power_th": result.power_th,
        "league": result.league,
        "monthly_usd": monthly,
        "pct_change": pct,
    }


def _search_single_coin(
    client: RollerCoinCalcClient,
    coin: str,
    target: float,
    start_power: float,
    on_progress: Callable[[str], None],
    max_queries: int = 40,
) -> tuple[CalcResult | None, bool]:
    """Coarse-walk forward from start_power, then bisect, until monthly_usd[coin]
    reaches `target` again. Used by run_full's reconciliation pass: a coin's shared
    "everyone bridged" target can be higher than that coin's own first bridge (some
    other coin needed more), and crossing yet another league boundary along the way
    can drop this coin back under its baseline — this keeps pushing forward for that
    one coin specifically until it recovers again.

    Returns (result, vanished). A coin that drops off the calculator entirely never
    reappears in a higher league, so if it goes missing before we've found a
    qualifying power, that's treated as certain — not a reason to keep burning
    queries hoping it comes back — and reported via the `vanished` flag rather than
    as an ordinary "ran out of budget" failure."""
    p = start_power
    prev_p = start_power
    lo = hi = None
    hi_result: CalcResult | None = None
    queries = 0
    consecutive_failures = 0

    while hi_result is None and queries < max_queries:
        p *= COARSE_FACTOR
        try:
            cur = client.query(p)
        except Exception as exc:
            consecutive_failures += 1
            on_progress(f"  [!] query at {p:,.1f} Th/s failed ({exc}) while extending {coin}'s search.")
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                return None, False
            continue
        consecutive_failures = 0
        queries += 1
        val = cur.monthly_usd.get(coin)
        if val is None:
            on_progress(f"  [!] {coin} is no longer mineable past {cur.power_th:,.1f} Th/s "
                        f"({cur.league}) — it won't reappear in a higher league, giving up on it.")
            return None, True
        if val >= target:
            lo, hi, hi_result = prev_p, cur.power_th, cur
            break
        prev_p = cur.power_th

    if hi_result is None:
        return None, False

    while queries < max_queries and hi - lo > hi * BRACKET_TOLERANCE:
        mid = (lo + hi) / 2
        try:
            res = client.query(mid)
        except Exception:
            break
        queries += 1
        val = res.monthly_usd.get(coin)
        if val is not None and val >= target:
            hi, hi_result = mid, res
        else:
            lo = mid

    return hi_result, False


def run_search(
    client: RollerCoinCalcClient,
    current_power: float,
    coins: list[str],
    on_progress: Callable[[str], None] = print,
) -> dict:
    """Every query the client makes returns ALL coins' figures, not just the one
    we're currently interested in — so instead of running a separate coarse walk
    and refine pass per coin, this drives ONE shared stream of queries and checks
    every still-pending coin against each result. A coin resolved as a side effect
    of probing another coin's bracket is exactly as valid as one found "for itself"
    — the site doesn't care why we asked. Once every pending coin has either
    resolved or a bracket is open on it, we bisect the tightest open bracket next;
    otherwise we push the shared coarse frontier forward.
    """
    on_progress(f"Baseline query at {current_power:,.1f} Th/s ...")
    baseline = client.query(current_power)
    queries = 1
    on_progress(f"  League: {baseline.league}")
    for c in coins:
        val = baseline.monthly_usd.get(c)
        on_progress(f"  {c:5s} monthly: {format_value(c, val)}" if val is not None else f"  {c:5s} monthly: (not found)")

    targets: dict[str, float] = {}
    pending: set[str] = set()
    for c in coins:
        if c in baseline.monthly_usd:
            targets[c] = baseline.monthly_usd[c]
            pending.add(c)
        else:
            on_progress(f"  [!] {c} not found on the calculator page — skipping.")

    results: dict[str, dict] = {}
    pages: list[dict] = []
    vanished: set[str] = set()

    # coin -> [lo_p (known to fail), hi_p (known to pass), CalcResult at hi_p]
    brackets: dict[str, list] = {}
    prev = baseline          # last point on the shared coarse frontier
    p = current_power
    leagues_crossed = 0
    consecutive_failures = 0

    def resolve(coin: str, result: CalcResult) -> None:
        results[coin] = {
            "power_th": result.power_th,
            "league": result.league,
            "monthly_usd": result.monthly_usd.get(coin),
            "gap_th": result.power_th - current_power,
        }
        pending.discard(coin)
        brackets.pop(coin, None)
        pages.append(_snapshot_page(f"{coin} bridge", coin, baseline.monthly_usd, result))
        on_progress(f"  [OK] {coin} bridged at {result.power_th:,.1f} Th/s "
                    f"(+{result.power_th - current_power:,.1f}) in {result.league} "
                    f"-> {format_value(coin, result.monthly_usd.get(coin))}")

    while pending and leagues_crossed < MAX_LEAGUES and queries < MAX_QUERIES:
        if brackets:
            # Refine whichever open bracket is tightest — but the query still gets
            # checked against every pending coin below, not just this one.
            refining_coin = min(brackets, key=lambda c: brackets[c][1] - brackets[c][0])
            lo, hi, _ = brackets[refining_coin]
            probe_p = (lo + hi) / 2
            is_coarse_step = False
        else:
            p *= COARSE_FACTOR
            probe_p = p
            is_coarse_step = True

        try:
            cur = client.query(probe_p)
        except Exception as exc:
            consecutive_failures += 1
            on_progress(f"  [!] query at {probe_p:,.1f} Th/s failed ({exc}).")
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                on_progress(f"  [!] {consecutive_failures} failed queries in a row — "
                            f"stopping early with what's been found so far.")
                break
            continue
        consecutive_failures = 0
        queries += 1

        if is_coarse_step and cur.league != prev.league:
            leagues_crossed += 1
            on_progress(f"  -> crossed into league: {cur.league}  (at {cur.power_th:,.1f} Th/s)")

        for coin in list(pending):
            target = targets[coin]
            val = cur.monthly_usd.get(coin)
            if val is None:
                if coin not in brackets:
                    # Present at baseline (guaranteed — only baseline-present coins ever
                    # enter `pending`) but missing here, without ever having crossed its
                    # target. A coin that drops off the table never reappears in a higher
                    # league, so stop spending queries hunting for it instead of dragging
                    # the loop out toward MAX_LEAGUES/MAX_QUERIES for nothing.
                    pending.discard(coin)
                    vanished.add(coin)
                    on_progress(f"  [!] {coin} is no longer mineable past {cur.power_th:,.1f} Th/s "
                                f"({cur.league}) — it won't reappear in a higher league, giving up on it.")
                continue
            if coin in brackets:
                lo, hi, hi_res = brackets[coin]
                if val >= target and cur.power_th < hi:
                    brackets[coin] = [lo, cur.power_th, cur]
                elif val < target and cur.power_th > lo:
                    brackets[coin] = [cur.power_th, hi, hi_res]
            elif val >= target:
                brackets[coin] = [prev.power_th, cur.power_th, cur]

        for coin in list(brackets):
            lo, hi, hi_res = brackets[coin]
            if hi - lo <= hi * BRACKET_TOLERANCE:
                resolve(coin, hi_res)

        if is_coarse_step:
            prev = cur

    for coin in pending:
        on_progress(f"  [!] {coin}: no bridge found within {MAX_LEAGUES} leagues / {MAX_QUERIES} queries — giving up.")

    # Coins can resolve out of order (a shared query can settle a higher-power
    # bracket before a lower one) — sort pages lowest-power-first for browsing.
    pages.sort(key=lambda pg: pg["power_th"])

    return {
        "current_power_th": current_power,
        "current_league": baseline.league,
        "selected_coins": coins,
        # Every query returns all coins for free — keep them all so the chart can
        # show unselected coins too, not just the ones actually bridge-searched.
        "baseline_monthly_usd": {c: baseline.monthly_usd.get(c) for c in ALL_TICKERS},
        "bridges": results,
        "pages": pages,
        "vanished_coins": sorted(vanished),
    }


def run_full(
    client: RollerCoinCalcClient,
    current_power: float,
    coins: list[str],
    on_progress: Callable[[str], None] = print,
) -> dict:
    """run_search(), then settle on one shared target power: the highest per-coin
    bridge — the point where every selected coin is at/above its own baseline
    individually. Coins whose own bridge sits below that shared target CAN land
    back under their baseline at it, if reaching some other coin's higher bridge
    means crossing one more league boundary of its own along the way. Rather than
    just reporting that as a fait accompli, this keeps extending any coin that's
    negative at the current shared target — which can push the target higher
    still and re-break a coin that was fine a moment ago — until every selected
    coin actually holds at/above its baseline there, or the reconciliation round
    cap is hit (in which case the label says so instead of claiming "all bridged")."""
    report = run_search(client, current_power, coins, on_progress)
    bridges = report["bridges"]
    baseline_usd = report["baseline_monthly_usd"]
    bridge_pages = {pg["coin"]: pg for pg in report["pages"] if pg["coin"] is not None}

    fully_reconciled = True
    unreconcilable: set[str] = set()  # coins that can NEVER hold at the shared target — they
    # vanish for good before they'd recover, so no amount of further searching would help.
    for round_num in range(1, MAX_RECONCILE_ROUNDS + 1):
        selected_with_bridge = [c for c in coins if c in bridges]
        if not selected_with_bridge:
            break
        winning_coin = max(selected_with_bridge, key=lambda c: bridges[c]["power_th"])
        target_snapshot = bridge_pages[winning_coin]
        target_power = target_snapshot["power_th"]

        # A coin can go straight from "resolved" to fully gone at the target — never
        # showing up as merely negative at any point we checked — if it vanishes
        # outright rather than just dipping. Its stale earlier bridge no longer means
        # anything at the power we actually landed on, so drop it here too; the chart
        # already renders it correctly from the live snapshot regardless.
        vanished_at_target = [
            c for c in selected_with_bridge
            if c != winning_coin and target_snapshot["monthly_usd"].get(c) is None
        ]
        for c in vanished_at_target:
            on_progress(f"  [!] {c} is no longer mineable at the shared target "
                        f"({target_power:,.1f} Th/s, {target_snapshot['league']}) — "
                        f"its earlier bridge no longer applies, dropping it.")
            del bridges[c]
            bridge_pages.pop(c, None)
            report["pages"] = [pg for pg in report["pages"] if pg["coin"] != c]
            unreconcilable.add(c)
            fully_reconciled = False
        if vanished_at_target:
            continue  # selected_with_bridge/winning_coin may have changed — recompute

        negative = [
            c for c in selected_with_bridge
            if c != winning_coin and (target_snapshot["pct_change"].get(c) or 0) < 0
        ]
        if not negative:
            break

        on_progress(f"\nAt shared target {target_power:,.1f} Th/s, {', '.join(negative)} "
                    f"{'dips' if len(negative) == 1 else 'dip'} back below baseline — "
                    f"extending the search for {'it' if len(negative) == 1 else 'them'} "
                    f"(reconcile round {round_num}/{MAX_RECONCILE_ROUNDS})...")
        for c in negative:
            extended, vanished = _search_single_coin(client, c, baseline_usd[c], target_power, on_progress)
            if extended is None:
                if vanished:
                    # Confirmed gone for good somewhere past this power — trying harder
                    # wouldn't help, but the coin is still left negative at whatever
                    # power we're actually displaying, so this is NOT "fully bridged".
                    # Drop its stale earlier bridge and flag it so the chart can
                    # explain why, instead of showing an unexplained red bar.
                    del bridges[c]
                    bridge_pages.pop(c, None)
                    report["pages"] = [pg for pg in report["pages"] if pg["coin"] != c]
                    unreconcilable.add(c)
                    fully_reconciled = False
                else:
                    on_progress(f"  [!] {c}: couldn't find a further recovery point — "
                                f"leaving its earlier (now negative) bridge in place.")
                    fully_reconciled = False
                continue
            bridges[c] = {
                "power_th": extended.power_th,
                "league": extended.league,
                "monthly_usd": extended.monthly_usd.get(c),
                "gap_th": extended.power_th - current_power,
            }
            new_page = _snapshot_page(f"{c} bridge", c, baseline_usd, extended)
            report["pages"] = [pg for pg in report["pages"] if pg["coin"] != c]
            report["pages"].append(new_page)
            bridge_pages[c] = new_page
            on_progress(f"  [OK] {c} re-bridged at {extended.power_th:,.1f} Th/s "
                        f"(+{extended.power_th - current_power:,.1f}) in {extended.league} "
                        f"-> {format_value(c, extended.monthly_usd.get(c))}")
    else:
        fully_reconciled = False

    report["pages"].sort(key=lambda pg: pg["power_th"])

    selected_with_bridge = [c for c in coins if c in bridges]
    if selected_with_bridge:
        winning_coin = max(selected_with_bridge, key=lambda c: bridges[c]["power_th"])
        source_page = bridge_pages[winning_coin]
    else:
        # No coin bridged — nothing rose above baseline, so the "shared target" is
        # just the baseline itself (0% change everywhere it's known). Leave
        # fully_reconciled as-is: if it's still True, nothing ever went wrong (no
        # selected coin crossed anything to begin with); if something was flagged
        # unreconcilable along the way, that should still show through.
        source_page = {
            "label": "Current power",
            "coin": None,
            "power_th": current_power,
            "league": report["current_league"],
            "monthly_usd": dict(baseline_usd),
            "pct_change": {c: (0.0 if v is not None else None) for c, v in baseline_usd.items()},
        }

    on_progress(f"\nShared target power: {source_page['power_th']:,.1f} Th/s "
                f"({source_page['league']}) — reusing that snapshot for every coin.")
    final_page = dict(source_page)
    final_page["label"] = "Shared target (all bridged)" if fully_reconciled else "Shared target (best effort)"
    final_page["coin"] = None
    report["pages"].append(final_page)
    report["pages"].sort(key=lambda pg: pg["power_th"])

    report["target_power_th"] = final_page["power_th"]
    report["target_league"] = final_page["league"]
    report["final_monthly_usd"] = final_page["monthly_usd"]
    report["pct_change"] = final_page["pct_change"]
    report["unreconcilable_coins"] = sorted(unreconcilable)
    return report


def main() -> None:
    coins = _load_coin_selection()
    print(f"Coins to bridge-search: {', '.join(coins)}")
    current_power = _prompt_power()

    with RollerCoinCalcClient(headless=True) as client:
        report = run_full(client, current_power, coins)

    DATA_DIR.mkdir(exist_ok=True)
    OUTPUT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"\n{'Coin':6s} {'Bridge Th/s':>14s} {'Gap Th/s':>12s} {'League':>14s} {'Monthly':>14s}")
    for coin in coins:
        b = report["bridges"].get(coin)
        if not b:
            print(f"{coin:6s} {'(not found)':>14s}")
            continue
        print(f"{coin:6s} {b['power_th']:>14,.1f} {b['gap_th']:>12,.1f} {b['league']:>14s} "
              f"{format_value(coin, b['monthly_usd']):>14s}")

    tp = report["target_power_th"]
    print(f"\nShared target: {tp:,.1f} Th/s (+{tp - current_power:,.1f}) — {report['target_league']}")
    print(f"{'Coin':6s} {'% change':>10s} {'New value':>14s}")
    for coin in coins:
        pct = report["pct_change"].get(coin)
        val = report["final_monthly_usd"].get(coin)
        if pct is None:
            print(f"{coin:6s} {'(n/a)':>10s}")
        else:
            print(f"{coin:6s} {pct:>+9.1f}% {format_value(coin, val):>14s}")

    print(f"\nSaved to {OUTPUT_JSON}")


if __name__ == "__main__":
    main()
