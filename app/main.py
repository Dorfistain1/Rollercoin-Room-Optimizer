"""
main.py — Parse rooms and inventory, download only your miners, visualize.

Drop your RollerCoin HTML pages into html_page/ then run:
  python main.py

How HTML pages are classified:
  • Each unique set of placed miners = one room.
  • If a page's placed miners exactly match a room already seen, it is treated
    as an inventory capture of that room (opens the inventory modal, copies HTML).
  • Limitation: two genuinely different rooms with identical miner layouts would
    be misclassified. This is extremely unlikely in practice.

Flow:
  1. Classify every .html in html_page/ as a room page or inventory page.
  2. Parse room pages -> placed_room*.json
  3. Download any missing miner images / data from minaryganar.com.
  4. Re-parse rooms with fresh miners_data for accurate display names.
  5. Merge all inventory pages -> count per miner name.
  6. Download any inventory miners not yet in miners/ .
  7. Sort merged inventory by power (highest first) -> inventory.json.
  8. Render each room -> vis/room1.png, vis/room2.png, ...
  9. Clean up html_page/ companion _files/ folders.
"""

import json
import re
import sys
import argparse
from datetime import datetime, timezone
from pathlib import Path

from bs4 import BeautifulSoup

# Ensure UTF-8 on Windows (miner names can contain non-ASCII characters)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# ── Import helpers from sibling modules ──────────────────────────────────────
from parse_room import (
    HTML_DIR,
    OUT_DIR,
    build_slug_index,
    build_placed_output,
    cleanup_html_dir,
    load_miners_index,
    parse_inventory,
    parse_placed_miners,
    print_placed_summary,
)
from scrape_miners import lookup_miner, lookup_miner_by_slug, MATCH_LOG as _MATCH_LOG_PATH
from visualize_room import VIS_DIR, load_first_frame, render_one, find_all_placed


# ── Download progress helper ──────────────────────────────────────────────────

def _run_downloads(label: str, tasks: list, fetch_fn, desc_fn=None) -> None:
    """
    Run fetch_fn(task) for each task with a live two-line display:
      Line 1: progress bar with % complete and ETA
      Line 2: last status line from the scraper (updates in place)

    fetch_fn receives the raw task item.
    desc_fn(task) -> str  optional label shown on line 2 before each fetch.
    """
    from tqdm import tqdm as _tqdm

    _orig = sys.stdout  # hold direct reference before any redirect

    prog = _tqdm(
        total=len(tasks),
        desc=label,
        unit="miner",
        position=0,
        leave=True,
        file=_orig,
        dynamic_ncols=True,
        bar_format="{desc}: {percentage:3.0f}%|█{bar}█| {n}/{total} [{elapsed}<{remaining}]",
    )
    stat = _tqdm(
        total=0,
        bar_format="  {desc}",
        position=1,
        leave=False,
        file=_orig,
    )

    class _Redirect:
        """Intercepts scraper print() calls; feeds last line to stat bar."""
        _buf = ""
        _lines: list[str] = []
        _head: str = ""

        def set_head(self, h: str | None):
            self._head = (h or "")[:60]
            # refresh to show new head even if no sub-lines yet
            if not self._lines:
                stat.set_description_str(self._head, refresh=True)

        def clear(self):
            self._buf = ""
            self._lines.clear()
            self._head = ""
            stat.set_description_str("", refresh=True)

        def write(self, s):
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                clean = line.strip()
                if clean:
                    # accumulate sub-steps for the current task
                    self._lines.append(clean)
                    # keep only the last few to avoid overflow
                    recent = self._lines[-6:]
                    # Single-line in-place description so old content is replaced
                    combined = (self._head + " — " if self._head else "") + " | ".join(recent)
                    stat.set_description_str(combined[:120], refresh=True)
            return len(s)

        def flush(self):
            pass

    rd = _Redirect()
    for task in tasks:
        head = desc_fn(task) if desc_fn else ""
        rd.set_head(head)
        sys.stdout = rd
        try:
            fetch_fn(task)
        finally:
            sys.stdout = _orig
            # clear any accumulated sub-lines for the next task
            rd.clear()
        prog.update(1)

    stat.close()
    prog.close()


# ── Helpers ───────────────────────────────────────────────────────────────────

def room_fingerprint(racks: list[list[dict]]) -> frozenset:
    """Canonical slug set — used to detect duplicate room saves."""
    return frozenset(m["slug"] for rack in racks for m in rack)


def parse_one(path: Path, miners_index: dict, room_num: int) -> list[list[dict]]:
    """Parse a single HTML file and save placed_room<N>.json."""
    slug_index = build_slug_index(miners_index)
    soup = BeautifulSoup(path.read_bytes(), "lxml")
    racks = parse_placed_miners(soup, slug_index)
    if not racks:
        return []
    output = build_placed_output(racks, path.name)
    out = OUT_DIR / f"placed_room{room_num}.json"
    out.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
    return racks


def collect_slugs(racks: list[list[dict]]) -> dict[str, str]:
    """Return {slug: display_name} for every miner in racks."""
    seen: dict[str, str] = {}
    for rack in racks:
        for miner in rack:
            if miner["slug"] not in seen:
                seen[miner["slug"]] = miner["name"]
    return seen


def _is_sorted_inventory(soup) -> bool:
    """
    Return True if the page contains an inventory modal whose entries appear
    to be sorted high→low by power or bonus.

    The game sorts inventory by power (default) or bonus before the user saves.
    A strongly-descending sequence (≤10% inversions) is a reliable signal.
    At least 3 entries with values are required to avoid false positives.
    """
    batch = parse_inventory(soup)
    if not batch:
        return False

    entries = list(batch.values())

    def _mostly_descending(vals: list[float]) -> bool:
        if len(vals) < 3:
            return False
        inv = sum(1 for i in range(len(vals) - 1) if vals[i] < vals[i + 1])
        return inv / (len(vals) - 1) <= 0.10

    powers = [e["power_th"] for e in entries if e.get("power_th") is not None]
    if _mostly_descending(powers):
        return True

    bonuses = [e["bonus_pct"] for e in entries if e.get("bonus_pct") is not None]
    if _mostly_descending(bonuses):
        return True

    return False


def _is_forced_1cell_inventory(path: Path) -> bool:
    """Return True if the filename signals a 1-cell-only inventory capture.

    Naming convention:
      power1cell.html  / power1cell1.html  / power1cell2.html  …  (sorted by power)
      bonus1cell.html  / bonus1cell1.html  / bonus1cell2.html  …  (sorted by bonus)

    These files contain ONLY 1-cell miners and the pipeline validates that
    every parsed entry is actually a 1-cell miner.
    """
    return bool(re.fullmatch(r"(power|bonus)1cell\d*", path.stem, re.IGNORECASE))


def _is_forced_inventory(path: Path) -> bool:
    """Return True if the filename stem signals an inventory capture.

    Files named  power, power1, power2, … or bonus, bonus1, bonus2, …
    (case-insensitive) are always treated as inventory pages regardless of
    their placed-miner content.  This lets the user handle the edge case
    of two rooms with identical miner layouts.

    NOTE: 1-cell inventory files (power1cell*, bonus1cell*) are handled
    separately by _is_forced_1cell_inventory and are NOT matched here.
    """
    return bool(re.fullmatch(r"(power|bonus)\d*", path.stem, re.IGNORECASE))


def classify_pages(paths: list[Path], miners_index: dict) -> tuple[
    list[tuple[int, Path]],   # [(room_num, path), ...]
    list[Path],               # inventory pages
    list[Path],               # 1-cell-only inventory pages
]:
    """
    Split HTML files into room pages and inventory pages.

    Classification order (first match wins):
      1. Filename stem matches power / power1 / bonus / bonus2 / …  → inventory
      2. Placed-miner fingerprint matches a previously seen room      → check sort
         2a. If the new file has a sorted inventory (and the old one doesn't)
             → new file is inventory  (expected case)
         2b. If the old file has a sorted inventory (and the new one doesn't)
             → old file was misclassified; swap: old → inventory, new → room
         2c. If neither / both are sorted → keep first-seen as room
      3. Otherwise                                                    → new room
    """
    slug_index = build_slug_index(miners_index)
    seen: dict[frozenset, tuple[int, Path]] = {}   # fingerprint -> (room_num, path)
    room_pages: list[tuple[int, Path]] = []
    inv_pages: list[Path] = []
    inv_1cell_pages: list[Path] = []
    room_num = 1

    for path in paths:
        if _is_forced_1cell_inventory(path):
            sort_by = "power" if path.stem.lower().startswith("power") else "bonus"
            print(f"  [1-cell Inventory/{sort_by}] {path.name}  (filename convention)")
            inv_1cell_pages.append(path)
            continue

        if _is_forced_inventory(path):
            print(f"  [Inventory] {path.name}  (filename convention)")
            inv_pages.append(path)
            continue

        soup = BeautifulSoup(path.read_bytes(), "lxml")
        racks = parse_placed_miners(soup, slug_index)

        if not racks:
            print(f"  [!] {path.name}: no placed miners found, skipping.")
            continue

        fp = room_fingerprint(racks)
        if fp in seen:
            prev_room_num, prev_path = seen[fp]

            # Determine which file is the inventory by checking sort order.
            cur_sorted  = _is_sorted_inventory(soup)
            prev_sorted = _is_sorted_inventory(
                BeautifulSoup(prev_path.read_bytes(), "lxml")
            )

            if prev_sorted and not cur_sorted:
                # The file we already called a room is actually the inventory — swap.
                print(
                    f"  [!] Reclassifying: '{prev_path.name}' is inventory "
                    f"(sorted by power/bonus), '{path.name}' is Room {prev_room_num}"
                )
                room_pages = [(rn, rp) for rn, rp in room_pages if rp != prev_path]
                inv_pages.append(prev_path)
                room_pages.append((prev_room_num, path))
                seen[fp] = (prev_room_num, path)
            else:
                # Current file is inventory (or we can't tell — keep first-seen as room)
                reason = "sorted inventory" if cur_sorted else f"matches Room {prev_room_num}"
                print(f"  [Inventory] {path.name}  ({reason})")
                inv_pages.append(path)
        else:
            seen[fp] = (room_num, path)
            room_pages.append((room_num, path))
            print(f"  [Room {room_num}]    {path.name}")
            room_num += 1

    room_pages.sort(key=lambda x: x[0])   # restore sequential order after any swaps
    return room_pages, inv_pages, inv_1cell_pages


def build_inventory_output(
    merged: dict[str, dict],
    source_files: list[str],
) -> dict:
    """Build the inventory dict sorted by actual power_th (highest first)."""
    entries = list(merged.values())   # values already contain 'name', 'rarity', etc.

    # Sort: known power descending, unknowns last
    entries.sort(
        key=lambda e: (e.get("power_th") is not None, e.get("power_th") or 0),
        reverse=True,
    )

    return {
        "parsed_at": datetime.now(timezone.utc).isoformat(),
        "source_files": source_files,
        "total_miners": sum(e["count"] for e in entries),
        "unique_miners": len(entries),
        "miners": entries,
    }


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    # ── Parse flags ───────────────────────────────────────────────────────
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--max", dest="use_max", action="store_true",
                        help="Cap optimised power at a user-specified league boundary.")
    parser.add_argument("--min", dest="use_min", action="store_true",
                        help="Only show output if the target minimum power can be reached.")
    parser.add_argument("--add", dest="add_delta", type=lambda v: __import__("optimizer").parse_ph_number(v), default=None,
                        metavar="PH",
                        help="Add up to this much power (Ph/s) via swaps. The optimizer "
                             "figures out your current power itself and targets "
                             "current + this amount, never going over — no manual math "
                             "needed like with --max.")
    parser.add_argument("--merge", dest="merge_budget", type=float, default=None,
                        metavar="RLT",
                        help="RLT budget for merge planning. Pass -1 to ignore RLT cost "
                             "(parts/efficiency/gain limits still apply). "
                             "Requires parts.html in html_page/.")
    args, _ = parser.parse_known_args()
    if args.add_delta is not None:
        args.add_delta *= 1000.0   # CLI takes Ph/s; internals are Th/s

    if args.use_max and args.add_delta is not None:
        parser.error("--max and --add are mutually exclusive — pick one.")

    # Ensure required directories exist (fresh installs from zip won't have them)
    HTML_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    VIS_DIR.mkdir(parents=True, exist_ok=True)
    (HTML_DIR.parent / "miners").mkdir(parents=True, exist_ok=True)

    all_paths = sorted(HTML_DIR.glob("*.html"), reverse=True)
    if not all_paths:
        print(f"No .html files found in {HTML_DIR}/")
        print("Drop RollerCoin HTML pages there and re-run.")
        return

    print(f"Found {len(all_paths)} HTML file(s).\n")

    # ── Phase 1: classify pages ───────────────────────────────────────────
    print("=== Phase 1: classifying pages ===")
    miners_index = load_miners_index()
    room_pages, inv_pages, inv_1cell_pages = classify_pages(all_paths, miners_index)
    print(f"\n  {len(room_pages)} room(s), {len(inv_pages)} inventory page(s), {len(inv_1cell_pages)} 1-cell inventory page(s)\n")

    if not room_pages:
        print("No room pages found — nothing to do.")
        return

    # ── Phase 2: parse rooms (first pass) ────────────────────────────────
    print("=== Phase 2: parsing rooms ===")
    all_slugs: dict[str, str] = {}
    for room_num, path in room_pages:
        print(f"[Room {room_num}] {path.name}")
        racks = parse_one(path, miners_index, room_num)
        all_slugs.update(collect_slugs(racks))

    # ── Phase 3: download missing room miners ─────────────────────────────
    missing_room = [
        (slug, name)
        for slug, name in sorted(all_slugs.items())
        if load_first_frame(slug) is None
    ]
    if missing_room:
        print(f"\n=== Phase 3: downloading {len(missing_room)} missing room miner(s) ===")
        _run_downloads(
            label="Downloading",
            tasks=missing_room,
            fetch_fn=lambda t: lookup_miner_by_slug(t[0], html_name=t[1]),
            desc_fn=lambda t: t[1],
        )
        print()  # blank line after bars clear
    else:
        print("\n=== Phase 3: all room miner images present ===")

    # ── Phase 4: re-parse rooms with fresh miners_data ───────────────────
    print("\n=== Phase 4: re-parsing rooms ===")
    miners_index = load_miners_index()
    for room_num, path in room_pages:
        print(f"[Room {room_num}]")
        racks = parse_one(path, miners_index, room_num)
        if racks:
            print_placed_summary(racks)

    # ── Phase 5: merge inventory pages ───────────────────────────────────
    if inv_pages:
        print("=== Phase 5: merging inventory pages ===")
        merged: dict[str, dict] = {}
        for path in inv_pages:
            soup = BeautifulSoup(path.read_bytes(), "lxml")
            batch = parse_inventory(soup, miners_index)
            if batch:
                total_cards = sum(v["count"] for v in batch.values())
                print(f"  {path.name}: {total_cards} cards ({len(batch)} unique)")
                # Use max() for count — every save shows full stock, so
                # taking the max avoids double-counting across multiple saves.
                for key, data in batch.items():   # key = "name\x1frarity"
                    if key not in merged:
                        merged[key] = dict(data)
                    else:
                        merged[key]["count"] = max(merged[key]["count"], data["count"])
                        if merged[key]["power_th"] is None and data["power_th"] is not None:
                            merged[key]["power_th"] = data["power_th"]
                        if merged[key]["bonus_pct"] is None and data["bonus_pct"] is not None:
                            merged[key]["bonus_pct"] = data["bonus_pct"]
            else:
                print(f"  {path.name}: no inventory modal found")
        print(f"  Merged total: {sum(v['count'] for v in merged.values())} cards, {len(merged)} unique miners\n")

        # ── Phase 6: download inventory-only miners ───────────────────────
        # Normalize apostrophe variants and Cyrillic look-alike letters so names
        # like "Battle of the Сurrents" (Cyrillic С = U+0421) match the DB entry
        # that was stored with a Latin C.
        _CONFUSABLES = str.maketrans({
            '\u0410': 'A', '\u0412': 'B', '\u0421': 'C', '\u0415': 'E',
            '\u041A': 'K', '\u041C': 'M', '\u041D': 'H', '\u041E': 'O',
            '\u0420': 'P', '\u0422': 'T', '\u0425': 'X',
            '\u0430': 'a', '\u0435': 'e', '\u043E': 'o',
            '\u0440': 'p', '\u0441': 'c', '\u0445': 'x',
        })
        def _ninv(s: str) -> str:
            return s.translate(_CONFUSABLES).lower().replace("'", "").replace("\u2019", "")
        _mi_norm = {_ninv(n) for n in miners_index}
        inv_names_to_fetch = [
            data["name"] for data in merged.values()
            if _ninv(data["name"]) not in _mi_norm
        ]
        if inv_names_to_fetch:
            print(f"=== Phase 6: downloading {len(inv_names_to_fetch)} inventory-only miner(s) ===")
            _run_downloads(
                label="Downloading",
                    tasks=sorted(inv_names_to_fetch),
                    fetch_fn=lambda name: lookup_miner(name, expected_name=name, wait_on_retry=True),
                desc_fn=lambda name: name,
            )
            print()  # blank line after bars clear
        else:
            print("=== Phase 6: all inventory miners already downloaded ===")

        # ── Phase 7: save inventory.json sorted by power ─────────────────
        print("\n=== Phase 7: saving inventory.json ===")
        inv_output = build_inventory_output(
            merged,
            [p.name for p in inv_pages],
        )
        inv_path = OUT_DIR / "inventory.json"
        inv_path.write_text(json.dumps(inv_output, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"  Saved -> {inv_path}")
        print(f"  {inv_output['total_miners']} total cards, {inv_output['unique_miners']} unique miners\n")
    else:
        print("=== Phase 5–7: no inventory pages found, skipping ===\n")

    # ── Phase 7b: process 1-cell-only inventory pages ────────────────────
    if inv_1cell_pages:
        print("=== Phase 7b: processing 1-cell inventory pages ===")
        merged_1cell: dict[str, dict] = {}
        for path in inv_1cell_pages:
            soup = BeautifulSoup(path.read_bytes(), "lxml")
            # Re-load miners_index with the freshest data available
            fresh_index = load_miners_index()
            batch = parse_inventory(soup, fresh_index)
            if not batch:
                print(f"  {path.name}: no inventory modal found")
                continue
            total_cards = sum(v["count"] for v in batch.values())
            print(f"  {path.name}: {total_cards} cards ({len(batch)} unique)")

            # Validate: every miner should be 1-cell
            bad: list[str] = []
            for data in batch.values():
                name = data["name"]
                # Look up cells from miners_data
                db_entry = fresh_index.get(name)
                if db_entry is None:
                    # Try case-insensitive fallback
                    db_entry = next(
                        (v for k, v in fresh_index.items() if k.lower() == name.lower()),
                        None,
                    )
                cells = (db_entry or {}).get("cells")
                if cells is not None and cells != 1:
                    bad.append(f"{name} (cells={cells})")
            if bad:
                print(f"  [!] WARNING: {len(bad)} non-1-cell miner(s) found in '{path.name}':")
                for b in bad:
                    print(f"       - {b}")
                print(f"  [!] These will still be included but you should check your save.")

            for key, data in batch.items():
                if key not in merged_1cell:
                    merged_1cell[key] = dict(data)
                else:
                    merged_1cell[key]["count"] = max(merged_1cell[key]["count"], data["count"])
                    if merged_1cell[key]["power_th"] is None and data["power_th"] is not None:
                        merged_1cell[key]["power_th"] = data["power_th"]
                    if merged_1cell[key]["bonus_pct"] is None and data["bonus_pct"] is not None:
                        merged_1cell[key]["bonus_pct"] = data["bonus_pct"]

        if merged_1cell:
            # Determine primary sort from first file's stem
            sort_key = "bonus" if inv_1cell_pages[0].stem.lower().startswith("bonus") else "power"
            inv_1cell_output = build_inventory_output(merged_1cell, [p.name for p in inv_1cell_pages])
            # Add a metadata flag so consumers know it was validated as 1-cell
            inv_1cell_output["sort_hint"] = sort_key
            inv_1cell_output["cells_filter"] = 1

            inv_1cell_path = OUT_DIR / "inventory_1cell.json"
            inv_1cell_path.write_text(
                json.dumps(inv_1cell_output, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            print(f"  Saved -> {inv_1cell_path}")
            print(f"  {inv_1cell_output['total_miners']} total 1-cell cards, "
                  f"{inv_1cell_output['unique_miners']} unique miners\n")
    else:
        print("=== Phase 7b: no 1-cell inventory pages found, skipping ===\n")
    # ── Phase 8: render rooms ─────────────────────────────────────────────
    print("=== Phase 8: rendering rooms ===")
    VIS_DIR.mkdir(exist_ok=True)
    for placed_path in find_all_placed():
        render_one(placed_path)

    # ── Phase 9: verify miner matches ────────────────────────────────────
    import verify_matches as _vm
    _vm._collect_legacy_miners()        # queue any legacy-rarity miners for manual entry
    _vm._collect_missing_data_miners()  # queue miners with missing/zero DB data
    _log_path = Path(_MATCH_LOG_PATH)
    if _log_path.exists():
        import json as _json
        _log_entries = _json.loads(_log_path.read_text(encoding="utf-8"))
        if any(e.get("status") in ("pending", "legacy", "missing_data") for e in _log_entries):
            print("\n=== Phase 9: verifying miner name matches & legacy data ===")
            _vm.main()
        else:
            print("\n=== Phase 9: no pending match verifications ===")
    else:
        print("\n=== Phase 9: no pending match verifications ===")

    # ── Phase 10: select locked miners ───────────────────────────────────
    print("\n=== Phase 10: select locked miners ===")
    import select_locked as _sl
    _sl.main()

    # ── Phase 10.5: define miner set groups ──────────────────────────────
    print("\n=== Phase 10.5: define miner set groups ===")
    import select_sets as _ss
    _ss.main()

    # ── Phase 11: run optimizer (or merge planner) ───────────────────────
    _opt_result = None   # filled by whichever optimizer path runs; feeds the final totals
    _merge_result = None
    if args.merge_budget is not None:
        _budget_label = "RLT cost ignored" if args.merge_budget < 0 else f"budget: {args.merge_budget:.3f} RLT"
        print(f"\n=== Phase 11: merge planning ({_budget_label}) ===")
        import merge_planner as _mp
        import optimizer as _opt_m
        (OUT_DIR / "optimizer_swaps.json").unlink(missing_ok=True)  # no stale plan if merge aborts
        _rooms    = _opt_m.load_all_rooms()
        _inv_list = _opt_m.load_inventory()
        _mdb      = _opt_m.load_miners_data()
        _locked   = _opt_m.load_locked()
        _sgroups  = _opt_m.load_set_groups()
        _merge_result = _mp.run_merge_planning(
            html_dir=HTML_DIR,
            rooms=_rooms,
            inv_list=_inv_list,
            miners_db=_mdb,
            rlt_budget=args.merge_budget,
            set_groups=_sgroups,
            locked_set=_locked,
            use_max=args.use_max,
            use_min=args.use_min,
            add_delta=args.add_delta,
        )
        if _merge_result is None:
            # Parts file missing or no candidates — fall back to normal optimizer
            print("\n=== Phase 11 fallback: running normal optimizer ===")
            import optimizer as _opt
            _opt_result = _opt.main(use_max=args.use_max, use_min=args.use_min, add_delta=args.add_delta)
    else:
        print("\n=== Phase 11: running optimizer ===")
        import optimizer as _opt
        _opt_result = _opt.main(use_max=args.use_max, use_min=args.use_min, add_delta=args.add_delta)

    # ── Phase 12: visualise swaps ───────────────────────────────────────
    _swaps_path = OUT_DIR / "optimizer_swaps.json"
    if _swaps_path.exists():
        print("\n=== Phase 12: visualising swaps ===")
        import vis_swaps as _vs
        _vs.main()
    else:
        print("\n=== Phase 12: skipped (no swaps to visualise) ===")

    # ── Phase 13: cleanup ─────────────────────────────────────────────────
    print()
    cleanup_html_dir(HTML_DIR)

    # ── FINAL TOTALS — ALWAYS the very last output, whatever flags were used ──
    # (RULES.md "Output rules": the user must never have to scroll up for this.)
    if _merge_result is not None:
        _res = _merge_result
    else:
        _res = _opt_result
    if _res is not None:
        _ms  = _res.get("merge_steps", [])
        _sw  = _res.get("optimizer_swaps", [])
        _cur = _res.get("current_power_adj", 0.0)
        _mg  = sum(s["net_power_gain_th"] for s in _ms)
        _sg  = sum(s["delta_eff"] for s in _sw)
        _fin = _res.get("final_power_adj")
        if _fin is None:
            _fin = _cur + _mg + _sg
        else:
            # Per-swap deltas exclude the manual set-bonus offset; the adjusted final
            # power includes it. Derive swap gain from it so the lines add up.
            _sg = _fin - _cur - _mg
        print(f"\n{'=' * 60}")
        print(f"  FINAL TOTALS")
        print(f"  Current power              : {_cur:>12,.1f} Th/s")
        print(f"  Net merge gain (estimated) : +{_mg:>11,.1f} Th/s")
        print(f"  Net swap gain              : +{_sg:>11,.1f} Th/s")
        print(f"  {'─' * 42}")
        print(f"  Estimated final power      : {_fin:>12,.1f} Th/s")
        print(f"  RLT spent on merges        : {_res.get('rlt_used', 0.0):>12,.3f} RLT")
        if _res.get("note"):
            print(f"  NOTE: {_res['note']}")
        print(f"{'=' * 60}")


if __name__ == "__main__":
    main()

