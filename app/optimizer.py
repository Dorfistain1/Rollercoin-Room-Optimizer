"""
optimizer.py — Find optimal miner swaps to maximise total power.

Usage:
  python optimizer.py            # reads all placed_room*.json + inventory.json
  python optimizer.py --dry-run  # same but prints plan without writing anything

How total power is calculated:
  raw_power   = sum of every placed miner's power_th  (duplicates count)
  total_bonus = sum of each UNIQUE miner type's bonus_pct  (duplicates ignored)
  total_power = raw_power * (1 + total_bonus / 100)

Rack model:
  Each rack is a sequence of pair-slots ("shelves"). Racks are always fully
  packed (total cells always even). A pair-slot is either:
    • one 2-cell miner, OR
    • a pair of 1-cell miners
  1-cell miners are paired GLOBALLY within a rack, two at a time, in
  list-encounter order (1st-with-2nd, 3rd-with-4th, ...) — regardless of
  whether 2-cell miners sit between them in the rack's original list.
  Pair-slots are independent: a 2-cell can only swap with another 2-cell
  occupant or with a pair of 1-cell occupants, and vice-versa.

  Cross-slot 1-cell-pair consolidation (Type F):
    Sometimes the single best 1-cell inventory candidate for a 2-cell slot
    would, on its own, beat any Type A/B swap for that slot — but pairing it
    with a mediocre filler (Type B) drags the net gain down. If this happens
    independently on two different 2-cell slots, the optimizer can instead
    remove both 2-cell occupants, place the two standout 1-cell candidates
    together as a complete pair on one freed slot, and fill the other freed
    slot with a fresh 2-cell inventory candidate. Evaluated atomically as one
    swap (two apply_swap calls).

Swap chain collapsing:
  The algorithm works on an in-memory copy of the room state, so chains like
  A→B→B→C collapse automatically — the final diff vs the original state gives
  the minimal list of physical swaps for the user.
"""

import json
import re
import sys
from collections import Counter
from copy import deepcopy
from itertools import combinations
from pathlib import Path

# Ensure UTF-8 output on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

PLACED_GLOB    = "placed_room*.json"
_ROOT          = Path(__file__).parent.parent   # roomBuilder/
INVENTORY_JSON = _ROOT / "data/inventory.json"
MINERS_DATA    = _ROOT / "miners/miners_data.json"
LOCKED_JSON    = _ROOT / "data/locked.json"
PLACED_DIR     = _ROOT / "data"
SET_BONUS_JSON  = _ROOT / "data/set_bonus.json"
SET_GROUPS_JSON = _ROOT / "data/set_groups.json"


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def _norm_name(s: str) -> str:
    """Canonical comparison key: lowercase, no apostrophes, hyphens→underscores."""
    s = s.lower().replace("'", "").replace("\u2019", "").replace("-", "_")
    return re.sub(r"[^\w]+", "_", s).strip("_")


def load_miners_data() -> dict[str, dict]:
    """Return {name.lower(): record} from miners_data.json, plus normalised-name keys."""
    if not MINERS_DATA.exists():
        return {}
    with open(MINERS_DATA, encoding="utf-8") as f:
        data = json.load(f)
    index: dict[str, dict] = {}
    for m in data:
        index[m["name"].lower()] = m
        index[_norm_name(m["name"])] = m   # catches apostrophe/hyphen mismatches
    return index


def load_inventory() -> list[dict]:
    """Return the miners list from inventory.json."""
    if not INVENTORY_JSON.exists():
        return []
    with open(INVENTORY_JSON, encoding="utf-8") as f:
        return json.load(f)["miners"]


def load_all_rooms() -> list[dict]:
    """Return all placed_room*.json contents, sorted by filename."""
    paths = sorted(PLACED_DIR.glob(PLACED_GLOB))
    rooms = []
    for p in paths:
        with open(p, encoding="utf-8") as f:
            rooms.append(json.load(f))
    return rooms


def load_locked() -> set[tuple[int, int, int]]:
    """
    Load locked.json and return a set of (room_idx, rack_idx, miner_idx)
    tuples (0-based).  Returns an empty set if the file doesn't exist.
    """
    if not LOCKED_JSON.exists():
        return set()
    entries = json.loads(LOCKED_JSON.read_text(encoding="utf-8"))
    return {
        (e["room"] - 1, e["rack"], e["miner_idx"])
        for e in entries
    }


def load_set_groups() -> list[dict]:
    """Load set_groups.json. Returns empty list if file doesn't exist."""
    if not SET_GROUPS_JSON.exists():
        return []
    try:
        return json.loads(SET_GROUPS_JSON.read_text(encoding="utf-8"))
    except Exception:
        return []


def set_group_bonus(
    placed_names: list[str],
    set_groups: list[dict],
) -> tuple[float, float]:
    """
    Compute bonus contributions from all active set-group thresholds.

    placed_names: list of lowercased miner names (one entry per placed miner;
                  duplicates count independently).
    Returns (extra_pct, extra_raw_th):
      extra_pct    — added to the bonus multiplier  (e.g. 5.0 → +5%)
      extra_raw_th — added to effective power AFTER multiplication; NOT scaled
                     by the bonus % (so +5 000 TH stays +5 000 regardless of %)
    """
    extra_pct = 0.0
    extra_raw = 0.0
    for sg in set_groups:
        members_lower = {n.lower() for n in sg.get("member_names", [])}
        count = sum(1 for n in placed_names if n in members_lower)
        for threshold in sg.get("thresholds", []):
            # Support both key names for backwards compatibility
            min_m = threshold.get("min_members") or threshold.get("count", 0)
            if count >= min_m:
                if threshold.get("type") == "pct":
                    extra_pct += threshold["value"]
                else:  # raw_th
                    extra_raw += threshold["value"]
    return extra_pct, extra_raw


def load_set_bonus() -> float:
    """Return the saved set-bonus offset (bonus %), or 0.0 if not set."""
    if not SET_BONUS_JSON.exists():
        return 0.0
    try:
        data = json.loads(SET_BONUS_JSON.read_text(encoding="utf-8"))
        # Support old TH/s format gracefully — if only set_bonus_th present, ignore it
        return float(data.get("set_bonus_pct", 0.0))
    except Exception:
        return 0.0


def save_set_bonus(offset_pct: float) -> None:
    SET_BONUS_JSON.write_text(
        json.dumps({"set_bonus_pct": round(offset_pct, 2)}, indent=2),
        encoding="utf-8",
    )


def _prompt_set_bonus(raw_power: float, computed_bonus: float, current_offset_pct: float) -> float:
    """
    Show the computed total bonus and ask the user to confirm or enter
    the actual value shown in-game.  Returns the (possibly updated) bonus % offset.
    The offset accounts for set bonuses the system cannot detect automatically.
    """
    total_pct = computed_bonus + current_offset_pct
    print(f"\n  Computed bonus   : {computed_bonus:>10.2f} %")
    if current_offset_pct != 0.0:
        print(f"  Set-bonus offset : {current_offset_pct:>+10.2f} %")
        print(f"  Adjusted bonus   : {total_pct:>10.2f} %")
    print()
    print("  Enter the TOTAL bonus % shown in-game (e.g. 1031.42).")
    print("  This replaces the stored set-bonus offset — it does not add to it.")
    print("  Press Enter to keep the current value:")
    raw = input("  > ").strip().replace(",", ".").replace(" ", "").rstrip("%")
    if not raw:
        return current_offset_pct
    try:
        actual_bonus = float(raw)
    except ValueError:
        print("  [!] Invalid number — keeping previous set-bonus.")
        return current_offset_pct
    new_offset = actual_bonus - computed_bonus
    if abs(new_offset - current_offset_pct) > 0.01:
        print(f"  Set-bonus offset updated: {current_offset_pct:+.2f}% → {new_offset:+.2f}%")
        save_set_bonus(new_offset)
    return new_offset


PH = 1000.0  # 1 Ph/s = 1000 Th/s. Internals stay in Th/s; users only type/see Ph/s at prompts.


def fmt_ph(th: float) -> str:
    """Format a Th/s value as Ph/s for prompts."""
    return f"{th / PH:,.3f} Ph/s"


def parse_ph_number(raw: str) -> float | None:
    """
    Parse a user-typed Ph/s number. Accepts '91592', '91,592', '91,592.5',
    '91.592,5', '91.5' and '91,5'. A lone comma followed by exactly three digits
    ('91,592') is a thousands separator, since values are shown that way.
    Returns the number as typed (Ph/s), None if blank. Raises ValueError if junk.
    """
    raw = raw.strip().lower().replace(" ", "").replace("_", "").replace("'", "")
    raw = raw.removesuffix("ph/s").removesuffix("ph").rstrip("p")
    if not raw:
        return None
    if "," in raw and "." in raw:
        dec = "," if raw.rfind(",") > raw.rfind(".") else "."
        thou = "." if dec == "," else ","
        raw = raw.replace(thou, "").replace(dec, ".")
    elif "," in raw:
        if re.fullmatch(r"\d{1,3}(,\d{3})+", raw):
            raw = raw.replace(",", "")
        else:
            raw = raw.replace(",", ".")
    return float(raw)


def prompt_ph(label: str) -> float | None:
    """Ask for a power value in Ph/s. Returns Th/s, or None if blank/invalid."""
    raw = input(f"  {label} (Ph/s) > ")
    try:
        ph = parse_ph_number(raw)
    except ValueError:
        print(f"  [!] Invalid number — {label} ignored.")
        return None
    if ph is None:
        return None
    print(f"    -> {ph:,.3f} Ph/s")
    return ph * PH


def prompt_reported_ph(calc_th: float) -> float | None:
    """Ask for the in-game effective power; re-ask if it is far from the calculated value."""
    while True:
        val = prompt_ph("Reported effective")
        if val is None:
            return None
        if calc_th > 0 and abs(val - calc_th) / calc_th > 0.10:
            print(f"  [!] That is {abs(val - calc_th) / calc_th:.0%} away from the calculated "
                  f"{fmt_ph(calc_th)} — likely a typo.")
            if input("  Use it anyway? [y/N] > ").strip().lower() != "y":
                print("  Re-enter (blank = ignore):")
                continue
        return val


# ---------------------------------------------------------------------------
# Miner stats helpers
# ---------------------------------------------------------------------------

def miner_cells(name: str, miners_db: dict[str, dict]) -> int:
    """Return the cell count for a miner (1 or 2). Defaults to 2 if unknown."""
    rec = miners_db.get(name.lower(), {})
    return rec.get("cells", 2)


def miner_stats(name: str, power_th: float | None, bonus_pct: float | None,
                rarity: str | None, miners_db: dict[str, dict]) -> tuple[float, float]:
    """
    Return (power_th, bonus_pct) for a miner.
    Prefers explicitly provided values; falls back to miners_db lookup.
    Tries exact name, then normalised name (strips apostrophes/hyphens).
    """
    if power_th is not None and bonus_pct is not None:
        return power_th, bonus_pct

    rec = miners_db.get(name.lower()) or miners_db.get(_norm_name(name))
    if rec is None:
        print(f"  [!] miner_stats: '{name}' not found in DB — treating as 0 power/bonus")
        return power_th or 0.0, bonus_pct or 0.0
    rarities = rec.get("rarities", {})

    if rarity and rarity in rarities:
        tier = rarities[rarity]
        p = power_th if power_th is not None else tier.get("power_th")
        b = bonus_pct if bonus_pct is not None else (tier.get("bonus_pct") or 0.0)
        return p or 0.0, b

    # No rarity info — pick the best available tier
    best_p, best_b = power_th or 0.0, bonus_pct or 0.0
    found = False
    for tier in rarities.values():
        p = tier.get("power_th") or 0.0
        b = tier.get("bonus_pct") or 0.0
        if p > best_p:
            best_p, best_b, found = p, b, True
    if not found and (power_th is None):
        pass  # genuinely unknown miner
    return best_p, best_b


# ---------------------------------------------------------------------------
# Room state representation
# ---------------------------------------------------------------------------

class Miner:
    """A single placed miner with all info needed for optimisation."""
    __slots__ = ("name", "power_th", "bonus_pct", "cells", "rarity",
                 "room_idx", "rack_idx", "slot_idx", "position_in_slot",
                 "miner_rank", "locked")

    def __init__(self, name, power_th, bonus_pct, cells, rarity,
                 room_idx, rack_idx, slot_idx, position_in_slot=0,
                 miner_rank=0, locked=False):
        self.name = name
        self.power_th = power_th
        self.bonus_pct = bonus_pct
        self.cells = cells
        self.rarity = rarity
        self.room_idx = room_idx
        self.rack_idx = rack_idx
        self.slot_idx = slot_idx
        self.position_in_slot = position_in_slot  # 0 or 1 for 1-cell miners
        self.miner_rank = miner_rank               # index within the rack list
        self.locked = locked                       # True = cannot be swapped out

    def __repr__(self):
        return f"Miner({self.name!r}, {self.power_th:.0f}Th, {self.bonus_pct:.2f}%, {self.cells}cell)"


def build_state(rooms: list[dict], miners_db: dict[str, dict],
                locked_set: set[tuple[int, int, int]] | None = None) -> list[Miner]:
    """
    Build a flat list of Miner objects from all placed rooms.

    Rack miners are grouped into pair-slots (shelves):
      - a 2-cell miner gets its own slot (position 0)
      - 1-cell miners are paired GLOBALLY within the rack, two at a time, in
        list-encounter order: the 1st and 2nd 1-cell miners share a slot, the
        3rd and 4th share a slot, etc. — regardless of whether 2-cell miners
        sit between them in the rack list. Racks are always fully packed
        (total_cells always even), so every 1-cell miner has exactly one
        partner sharing its shelf.

    locked_set: set of (room_idx, rack_idx, miner_rank) that are locked.
    """
    if locked_set is None:
        locked_set = set()
    placed: list[Miner] = []
    for room_idx, room in enumerate(rooms):
        for rack_idx, rack in enumerate(room["racks"]):
            cells_list: list[int] = []
            for miner_data in rack:
                name = miner_data["name"]
                cells_list.append(miner_data.get("slot_size") or miner_cells(name, miners_db))

            one_cell_ranks = [r for r, c in enumerate(cells_list) if c == 1]

            # 2nd-of-pair miner_rank -> 1st-of-pair miner_rank
            pair_partner: dict[int, int] = {}
            for i in range(1, len(one_cell_ranks), 2):
                pair_partner[one_cell_ranks[i]] = one_cell_ranks[i - 1]

            slot_idx_counter = 0
            rank_to_slot: dict[int, int] = {}

            for miner_rank, miner_data in enumerate(rack):
                name = miner_data["name"]
                rarity = miner_data.get("rarity")
                cells = cells_list[miner_rank]
                p, b = miner_stats(name, None, None, rarity, miners_db)
                if p == 0.0:
                    print(f"  [!] '{name}' ({rarity}) has 0 power in DB — skipping as swap target")
                is_locked = p == 0.0 or (room_idx, rack_idx, miner_rank) in locked_set

                if cells == 2:
                    slot_idx = slot_idx_counter
                    slot_idx_counter += 1
                    pos_in_slot = 0
                else:  # 1-cell
                    if miner_rank in pair_partner:
                        # 2nd of pair — partner's slot already assigned
                        # (partner's miner_rank is always smaller).
                        slot_idx = rank_to_slot[pair_partner[miner_rank]]
                        pos_in_slot = 1
                    else:
                        # 1st of pair, or unpaired trailing (lone) 1-cell.
                        slot_idx = slot_idx_counter
                        slot_idx_counter += 1
                        pos_in_slot = 0

                rank_to_slot[miner_rank] = slot_idx

                m = Miner(name, p, b, cells, rarity,
                          room_idx, rack_idx, slot_idx, pos_in_slot,
                          miner_rank=miner_rank, locked=is_locked)
                placed.append(m)
    return placed


def rack_capacity(room: dict, rack_idx: int, miners_db: dict[str, dict]) -> int:
    """Total cells in a rack (inferred from placed miners, assuming full)."""
    rack = room["racks"][rack_idx]
    return sum(m.get("slot_size") or miner_cells(m["name"], miners_db) for m in rack)


# ---------------------------------------------------------------------------
# Power calculation
# ---------------------------------------------------------------------------

def total_power(
    placed: list[Miner],
    set_groups: list[dict] | None = None,
) -> tuple[float, float, float]:
    """Return (raw_power, miner_bonus_pct, effective_power).

    Miner bonus deduplicates by (name, rarity) pair.  Set-group bonuses apply
    on top using the formula:
      effective = raw * (1 + (miner_bonus + set_pct) / 100) + set_raw_th
    where set_raw_th is NOT multiplied by the bonus % (game rule).
    """
    raw = sum(m.power_th for m in placed)
    seen: set[tuple[str, str]] = set()
    bonus = 0.0
    for m in placed:
        key = (m.name.lower(), m.rarity or "common")
        if key not in seen:
            seen.add(key)
            bonus += m.bonus_pct
    set_pct = 0.0
    set_raw = 0.0
    if set_groups:
        placed_names = [m.name.lower() for m in placed]
        set_pct, set_raw = set_group_bonus(placed_names, set_groups)
    effective = raw * (1.0 + (bonus + set_pct) / 100.0) + set_raw
    return raw, bonus, effective


# ---------------------------------------------------------------------------
# Inventory management
# ---------------------------------------------------------------------------

def build_inventory_pool(inv_list: list[dict], miners_db: dict[str, dict]) -> dict[tuple, dict]:
    """
    Return {(name.lower(), rarity): {"name", "rarity", "count", "power_th", "bonus_pct", "cells"}}.
    Keyed by (name, rarity) so different rarities of the same miner are separate entries
    and the bonus dedup in _delta_power uses the actual rarity.
    """
    pool: dict[tuple, dict] = {}
    for entry in inv_list:
        name   = entry["name"]
        rarity = entry.get("rarity") or "common"
        count  = entry.get("count", 0)
        if count <= 0:
            continue
        p_th  = entry.get("power_th")
        b_pct = entry.get("bonus_pct")
        # Fallback to miners_db for the correct rarity tier
        if p_th is None or b_pct is None:
            p_th2, b_pct2 = miner_stats(name, p_th, b_pct, rarity, miners_db)
            p_th  = p_th  or p_th2
            b_pct = b_pct if b_pct is not None else b_pct2
        # If rarity defaulted to common but power_th suggests a different tier,
        # re-guess from miners_db so the correct rarity flows through to swaps.
        if rarity == "common" and p_th:
            rec = miners_db.get(name.lower())
            if rec is None:
                rec = miners_db.get(_norm_name(name))
            if rec:
                best_r, best_diff = "common", float("inf")
                for r_name, tier in rec.get("rarities", {}).items():
                    ref = tier.get("power_th")
                    if ref and abs(ref - p_th) < best_diff:
                        best_diff = abs(ref - p_th)
                        best_r = r_name
                if best_r != "common" and best_diff < p_th * 0.05:  # within 5%
                    rarity = best_r
                    key = (name.lower(), rarity)  # rekey with corrected rarity
        cells = miner_cells(name, miners_db)
        key = (name.lower(), rarity)
        pool[key] = {
            "name":      name,
            "rarity":    rarity,
            "count":     count,
            "power_th":  p_th  or 0.0,
            "bonus_pct": b_pct or 0.0,
            "cells":     cells,
        }
    return pool


# ---------------------------------------------------------------------------
# Swap evaluation helpers
# ---------------------------------------------------------------------------

def _delta_power(placed: list[Miner],
                 remove: list[Miner],
                 add_name: list[str],
                 add_power: list[float],
                 add_bonus: list[float],
                 add_rarity: list[str] | None = None,
                 set_groups: list[dict] | None = None) -> float:
    """
    Compute the change in effective_power if we remove `remove` miners and
    add miners described by (add_name, add_power, add_bonus, add_rarity).
    Returns positive if the swap improves power.

    Uses (name, rarity) as the bonus dedup key — consistent with total_power().
    """
    if add_rarity is None:
        add_rarity = ["common"] * len(add_name)

    raw, bonus, eff = total_power(placed, set_groups)

    # Count remaining (name, rarity) pairs after removal — mirrors total_power() key
    remove_set = {id(m) for m in remove}
    pairs_after_remove: dict[tuple, int] = {}
    for m in placed:
        if id(m) not in remove_set:
            k = (m.name.lower(), m.rarity or "common")
            pairs_after_remove[k] = pairs_after_remove.get(k, 0) + 1

    new_raw = raw
    new_bonus = bonus
    bonus_already_deducted: set[tuple] = set()
    for m in remove:
        new_raw -= m.power_th
        # Bonus disappears only if this (name, rarity) pair has no copies left
        k = (m.name.lower(), m.rarity or "common")
        if pairs_after_remove.get(k, 0) == 0 and k not in bonus_already_deducted:
            new_bonus -= m.bonus_pct
            bonus_already_deducted.add(k)

    # Add incoming miners using their actual rarity for bonus dedup
    already_present = set(pairs_after_remove.keys())
    for aname, ap, ab, ar in zip(add_name, add_power, add_bonus, add_rarity):
        new_raw += ap
        k = (aname.lower(), ar)
        if k not in already_present:
            new_bonus += ab
            already_present.add(k)

    # Set-group bonus for the simulated new state
    new_set_pct = 0.0
    new_set_raw = 0.0
    if set_groups:
        new_placed_names  = [m.name.lower() for m in placed if id(m) not in remove_set]
        new_placed_names += [n.lower() for n in add_name]
        new_set_pct, new_set_raw = set_group_bonus(new_placed_names, set_groups)

    new_eff = new_raw * (1.0 + (new_bonus + new_set_pct) / 100.0) + new_set_raw
    return new_eff - eff


class _FastEval:
    """
    Exact incremental replacement for the per-candidate full-room recompute
    that _delta_power() performs.

    For a fixed baseline ``placed`` it precomputes once: raw power, deduped
    bonus, effective power, (name, rarity) occurrence counts and per-set-group
    member counts.  For a candidate swap it then only touches the removed and
    added miners.  The arithmetic is performed in the SAME order and with the
    SAME operations as _delta_power() (raw: ``raw - p_rem... + p_add...``,
    bonus: deduct a removed key only when its last copy leaves, add an
    incoming key only if absent -- set_group_bonus summed group-by-group,
    threshold-by-threshold), so every value is bit-identical to the
    original, not merely close.  RULES.md semantics (bonus dedup by
    (name, rarity); set thresholds cumulative; set_raw added AFTER the
    multiplication; set counts NOT deduped) are therefore preserved.
    """

    def __init__(self, placed, set_groups):
        self.raw0, self.bonus0, self.eff0 = total_power(placed, set_groups)
        cnt: dict[tuple, int] = {}
        for m in placed:
            k = (m.name.lower(), m.rarity or "common")
            cnt[k] = cnt.get(k, 0) + 1
        self.cnt = cnt

        self._thr: list[list[tuple]] = []      # per group: [(min_members, is_pct, threshold)]
        self._members: list[set] = []
        for sg in (set_groups or []):
            self._members.append({n.lower() for n in sg.get("member_names", [])})
            self._thr.append([
                (th.get("min_members") or th.get("count", 0), th.get("type") == "pct", th)
                for th in sg.get("thresholds", [])
            ])
        self._ng_cache: dict[str, tuple] = {}
        base = [0] * len(self._members)
        for m in placed:
            for g in self.name_groups(m.name.lower()):
                base[g] += 1
        self.base_gcnt = base
        self._set_memo: dict[tuple, tuple] = {}

    def name_groups(self, name_l: str) -> tuple:
        """Indices of the set groups whose member_names contain this (lowercased) name."""
        r = self._ng_cache.get(name_l)
        if r is None:
            r = tuple(g for g, mem in enumerate(self._members) if name_l in mem)
            self._ng_cache[name_l] = r
        return r

    def set_value(self, counts: tuple) -> tuple:
        """(set_pct, set_raw) for given per-group member counts; same summation
        order as set_group_bonus()."""
        r = self._set_memo.get(counts)
        if r is None:
            pct = 0.0
            raw = 0.0
            for g, count in enumerate(counts):
                for min_m, is_pct, th in self._thr[g]:
                    if count >= min_m:
                        if is_pct:
                            pct += th["value"]
                        else:
                            raw += th["value"]
            r = (pct, raw)
            self._set_memo[counts] = r
        return r

    def removal(self, remove):
        """Context for removing `remove` (miners currently in ``placed``)."""
        cnt = self.cnt
        rem: dict[tuple, int] = {}
        keys = []
        for m in remove:
            k = (m.name.lower(), m.rarity or "common")
            keys.append(k)
            rem[k] = rem.get(k, 0) + 1
        r_raw = self.raw0
        r_bonus = self.bonus0
        deducted: set = set()
        for m, k in zip(remove, keys):
            r_raw -= m.power_th
            # Bonus disappears only if this (name, rarity) pair has no copies left
            if cnt[k] - rem[k] == 0 and k not in deducted:
                r_bonus -= m.bonus_pct
                deducted.add(k)
        gc = list(self.base_gcnt)
        for m in remove:
            for g in self.name_groups(m.name.lower()):
                gc[g] -= 1
        spct, sraw = self.set_value(tuple(gc))
        return (r_raw, r_bonus, rem, gc, spct, sraw)

    def eval1(self, ctx, ci):
        """New effective power after removing ctx and adding ONE candidate."""
        r_raw, r_bonus, rem, gc, spct, sraw = ctx
        k = ci[1]
        nr = r_raw + ci[2]
        if self.cnt.get(k, 0) - rem.get(k, 0) > 0:
            nb = r_bonus
        else:
            nb = r_bonus + ci[3]
        g = ci[5]
        if g:
            c = list(gc)
            for x in g:
                c[x] += 1
            spct, sraw = self.set_value(tuple(c))
        return nr * (1.0 + (nb + spct) / 100.0) + sraw

    def scan_pairs(self, ctx, info, keys, mode, pair_keys, best_delta, cap_on,
                   current_adj, set_bonus_pct, power_cap_adj, removed_power):
        """
        Scan every unordered 1-cell pair (i <= j) in list order, exactly like
        the original Type B (mode "B") / Type D (mode "D") nested loops.
        Returns (new_best_delta, entry1, entry2) for the LAST strict
        improvement over best_delta, or None if nothing improved.
        """
        r_raw, r_bonus, rem, gc, spct0, sraw0 = ctx
        cnt = self.cnt
        eff0 = self.eff0
        set_value = self.set_value
        n = len(info)
        pres = [(cnt.get(k, 0) - rem.get(k, 0)) > 0 for k in keys]
        is_B = mode == "B"
        bd = best_delta
        found = None
        for i in range(n):
            t1 = info[i]
            if is_B and t1[6]["count"] < 1:
                continue
            k1 = t1[1]
            g1 = t1[5]
            nr1 = r_raw + t1[2]
            nb1 = r_bonus if pres[i] else r_bonus + t1[3]
            p1 = t1[2]
            e1count2 = t1[6]["count"] >= 2
            for j in range(i, n):
                t2 = info[j]
                if j == i:
                    if not e1count2:
                        continue                      # c2 is c1 and count < 2
                    if pair_keys is not None and {k1} == pair_keys:
                        continue
                    nb = nb1                          # same (name, rarity): bonus counted once
                else:
                    k2 = t2[1]
                    if pair_keys is not None and k1 in pair_keys and k2 in pair_keys \
                            and {k1, k2} == pair_keys:
                        continue
                    if k2 == k1 or pres[j]:
                        nb = nb1
                    else:
                        nb = nb1 + t2[3]
                nr = nr1 + t2[2]
                g2 = t2[5]
                if g1 or g2:
                    c = list(gc)
                    for x in g1:
                        c[x] += 1
                    for x in g2:
                        c[x] += 1
                    spct, sraw = set_value(tuple(c))
                else:
                    spct = spct0
                    sraw = sraw0
                delta = (nr * (1.0 + (nb + spct) / 100.0) + sraw) - eff0
                if delta > bd:
                    if cap_on:
                        _draw = p1 + t2[2] - removed_power
                        if current_adj + delta + _draw * set_bonus_pct / 100.0 > power_cap_adj:
                            continue
                    bd = delta
                    found = (bd, t1[6], t2[6])
        return found


# ---------------------------------------------------------------------------
# Greedy optimiser
# ---------------------------------------------------------------------------

def find_best_swap(placed: list[Miner],
                   inv_pool: dict[str, dict],
                   rooms: list[dict],
                   miners_db: dict[str, dict],
                   set_groups: list[dict] | None = None,
                   power_cap_adj: float | None = None,
                   current_adj: float = 0.0,
                   set_bonus_pct: float = 0.0,
                   ) -> tuple[float, list[Miner], list[dict], dict | None] | None:
    """
    Find the single best swap that improves effective power.

    Returns (delta, miners_to_remove, inv_candidates_to_add, extra) or None.
    `extra` is None for ordinary swaps (Types A-E), or {"type": "F"} for
    Type F. For Type F, `miners_to_remove` is a 2-element list [M1, M2]
    (both 2-cell miners on different slots) and `inv_candidates_to_add` is a
    3-element list [C1, C2, Z]: C1+C2 (1-cell) go to M1's freed slot as a
    complete pair, and Z (2-cell) goes to M2's freed slot. Callers dispatch
    with two sequential apply_swap() calls — see main() /
    _run_optimizer_virtual().

    Swap types considered:
      A. 2-cell placed  →  1× 2-cell inventory
      B. 2-cell placed  →  2× 1-cell inventory (pair fills the slot)
      C. 1-cell pair placed  →  1× 2-cell inventory
      D. 1-cell pair placed  →  2× 1-cell inventory
      E. one member of an existing 1-cell pair-slot  →  1× 1-cell inventory
           (the slot remains a full pair; no free cell is ever left)
      F. Cross-slot 1-cell-pair consolidation: if two different unlocked
           2-cell slots S1 (holding M1) and S2 (holding M2) each have a
           standout "lone 1-cell" inventory candidate that would individually
           beat any Type A/B swap for that slot, remove M1 and M2, place the
           two candidates together as a complete 1-cell pair on one freed
           slot, and fill the other freed slot with a fresh 2-cell candidate.
           Avoids being forced into a (great 1-cell + mediocre filler)
           Type-B pair on either slot.

    power_cap_adj: if set, only consider swaps where the resulting adjusted
                   effective power does not exceed this value.
    current_adj:   the current adjusted effective power (used with power_cap_adj).
    set_bonus_pct: manual set-bonus offset % applied to adjusted power.
    """
    # ------------------------------------------------------------------
    # Fast, EXACT evaluation machinery (see _FastEval).  Every candidate
    # delta below is bit-for-bit what _delta_power() would return for the
    # same arguments; only the O(len(placed)) re-scan per candidate is gone.
    # Candidate iteration order, the strict ``delta > best_delta`` rule and
    # the cap test expressions are unchanged, so the winning swap (and tie
    # breaking) is identical to the original brute-force implementation.
    # ------------------------------------------------------------------
    fe = _FastEval(placed, set_groups)
    eff0 = fe.eff0
    cnt0 = fe.cnt
    cap_on = power_cap_adj is not None

    best_delta = 0.0
    best_remove: list[Miner] = []
    best_add: list[dict] = []   # list of inv_pool entries to take
    best_extra: dict | None = None

    # Index placed miners by (room, rack, slot) for easy slot-mate lookups
    slot_map: dict[tuple, list[Miner]] = {}
    for m in placed:
        key = (m.room_idx, m.rack_idx, m.slot_idx)
        slot_map.setdefault(key, []).append(m)

    inv_by_cells: dict[int, list[dict]] = {1: [], 2: []}
    for entry in inv_pool.values():
        c = entry["cells"]
        if c in inv_by_cells:
            inv_by_cells[c].append(entry)

    # Pre-sort inventory candidates by power descending for faster pruning
    for lst in inv_by_cells.values():
        lst.sort(key=lambda e: e["power_th"], reverse=True)

    # Per-candidate precomputed tuples (same order as the sorted lists):
    #   (name, key, power, bonus, rarity, set-group tuple, entry)
    # key == (name.lower(), rarity) is exactly the dedup key _delta_power uses
    # for incoming miners.
    cinfo: dict[int, list[tuple]] = {}
    ckeys: dict[int, list[tuple]] = {}
    for c, lst in inv_by_cells.items():
        infos = []
        for e in lst:
            nl = e["name"].lower()
            infos.append((e["name"], (nl, e["rarity"]), e["power_th"],
                          e["bonus_pct"], e["rarity"], fe.name_groups(nl), e))
        cinfo[c] = infos
        ckeys[c] = [t[1] for t in infos]
    one_info = cinfo[1]
    two_info = cinfo[2]

    # Iterate over every placed miner as a potential swap target
    evaluated: set[tuple] = set()  # avoid re-evaluating same slot twice

    # Exact-duplicate skipping.  Two slots whose removal "signature" is
    # identical (same ordered removed miners by name/rarity/power/bonus) yield
    # the very same ordered sequence of float deltas and cap decisions for a
    # given swap type (delta is a pure function of the signature + candidate).
    # The best-swap update uses a strict ``>``, so the later duplicate can
    # never replace the earlier one -> skipping it cannot change the result.
    seen_sig: set[tuple] = set()

    # Type F candidate collection: (slot_key, placed_miner, c_best, single1_delta)
    f_candidates: list[tuple[tuple, "Miner", dict, float]] = []

    def _msig(m):
        return (m.name.lower(), m.rarity or "common", m.power_th, m.bonus_pct)

    for m in placed:
        slot_key = (m.room_idx, m.rack_idx, m.slot_idx)
        if slot_key in evaluated:
            continue
        evaluated.add(slot_key)

        slot_miners = slot_map.get(slot_key, [m])
        # If every miner in this slot is locked, skip the whole slot
        if all(sm.locked for sm in slot_miners):
            continue

        if all(sm.cells == 2 for sm in slot_miners):
            # ── Slot holds a single 2-cell miner ─────────────────────────
            assert len(slot_miners) == 1
            placed_miner = slot_miners[0]
            if placed_miner.locked:
                continue  # 2-cell locked — skip entirely

            ctx = fe.removal([placed_miner])
            sig = ("AB", _msig(placed_miner))
            if sig not in seen_sig:
                seen_sig.add(sig)
                pm_key = (placed_miner.name.lower(), placed_miner.rarity or "common")
                pm_power = placed_miner.power_th

                # Type A: replace with a 2-cell inventory miner
                for ci in two_info:
                    if ci[1] == pm_key:
                        continue   # exact same (name, rarity) — no benefit
                    delta = fe.eval1(ctx, ci) - eff0
                    if cap_on:
                        _draw = ci[2] - pm_power
                        if current_adj + delta + _draw * set_bonus_pct / 100.0 > power_cap_adj:
                            continue
                    if delta > best_delta:
                        best_delta = delta
                        best_remove = [placed_miner]
                        best_add = [ci[6]]

                # Type B: replace with two 1-cell inventory miners
                found = fe.scan_pairs(ctx, one_info, ckeys[1], "B", None, best_delta,
                                      cap_on, current_adj, set_bonus_pct,
                                      power_cap_adj, pm_power)
                if found is not None:
                    best_delta, c1, c2 = found
                    best_remove = [placed_miner]
                    best_add = [c1, c2]

            # Type F candidate scan: would a top 1-cell inventory candidate,
            # placed ALONE on this slot, beat any Type A/B swap considered
            # above? This state is never actually applied — it's a ranking
            # heuristic to find promising (slot, candidate) pairs for the
            # post-loop combo search. Check top-2 (not just top-1) so the
            # combo search has variety when the best candidate has count==1.
            for ci in one_info[:2]:
                single1_delta = fe.eval1(ctx, ci) - eff0
                if single1_delta > 0:
                    f_candidates.append((slot_key, placed_miner, ci[6], single1_delta))

        else:
            # ── Slot holds two 1-cell miners (or a lone 1-cell) ──────────
            pair = slot_miners  # 1 or 2 miners

            if len(pair) == 2:
                # Only allow replacing the full pair if neither is locked
                if not any(sm.locked for sm in pair):
                    ctx = fe.removal(pair)
                    sig = ("CD", tuple(_msig(sm) for sm in pair))
                    if sig not in seen_sig:
                        seen_sig.add(sig)
                        pair_keys = {(sm.name.lower(), sm.rarity or "common") for sm in pair}
                        pair_power = sum(sm.power_th for sm in pair)

                        # Type C: replace pair with a 2-cell inventory miner
                        for ci in two_info:
                            if ci[1] in pair_keys:
                                continue
                            delta = fe.eval1(ctx, ci) - eff0
                            if cap_on:
                                _draw = ci[2] - pair_power
                                if current_adj + delta + _draw * set_bonus_pct / 100.0 > power_cap_adj:
                                    continue
                            if delta > best_delta:
                                best_delta = delta
                                best_remove = list(pair)
                                best_add = [ci[6]]

                        # Type D: replace pair with two better 1-cell inventory miners
                        found = fe.scan_pairs(ctx, one_info, ckeys[1], "D", pair_keys,
                                              best_delta, cap_on, current_adj,
                                              set_bonus_pct, power_cap_adj, pair_power)
                        if found is not None:
                            best_delta, c1, c2 = found
                            best_remove = list(pair)
                            best_add = [c1, c2]

            # Type E: swap one individual 1-cell miner (skip if locked)
            for target in pair:
                if target.locked:
                    continue
                sig = ("E", _msig(target))
                if sig in seen_sig:
                    continue
                seen_sig.add(sig)
                ctx = fe.removal([target])
                t_key = (target.name.lower(), target.rarity or "common")
                t_power = target.power_th
                for ci in one_info:
                    if ci[1] == t_key:
                        continue
                    delta = fe.eval1(ctx, ci) - eff0
                    if cap_on:
                        _draw = ci[2] - t_power
                        if current_adj + delta + _draw * set_bonus_pct / 100.0 > power_cap_adj:
                            continue
                    if delta > best_delta:
                        best_delta = delta
                        best_remove = [target]
                        best_add = [ci[6]]

    # ── Type F: cross-slot 1-cell-pair consolidation ─────────────────────
    # If two DIFFERENT unlocked 2-cell slots each have a standout "lone
    # 1-cell" inventory candidate (collected above), pairing those two
    # candidates together on one freed slot — while filling the other freed
    # slot with a fresh 2-cell candidate — can beat forcing each slot into
    # its own (great-1cell + mediocre-filler) Type-B swap.
    if len(f_candidates) >= 2:
        f_candidates.sort(key=lambda t: t[3], reverse=True)
        shortlist = f_candidates[:4]

        for (slot_key1, m1, c1, _), (slot_key2, m2, c2, _) in combinations(shortlist, 2):
            if slot_key1 == slot_key2:
                continue  # must be different slots

            if c1 is c2 and c1["count"] < 2:
                continue  # same inventory entry, not enough copies for a pair

            for M_pair, M_filler, ca, cb in (
                (m1, m2, c1, c2),
                (m2, m1, c2, c1),
            ):
                for z in inv_by_cells[2][:2]:
                    if (z["name"].lower() == M_filler.name.lower() and
                            z["rarity"] == (M_filler.rarity or "common")):
                        continue  # no benefit — same (name, rarity) as removed

                    delta = _delta_power(
                        placed,
                        [M_pair, M_filler],
                        [ca["name"], cb["name"], z["name"]],
                        [ca["power_th"], cb["power_th"], z["power_th"]],
                        [ca["bonus_pct"], cb["bonus_pct"], z["bonus_pct"]],
                        [ca["rarity"], cb["rarity"], z["rarity"]],
                        set_groups=set_groups,
                    )
                    if power_cap_adj is not None:
                        _draw = (ca["power_th"] + cb["power_th"] + z["power_th"]
                                 - M_pair.power_th - M_filler.power_th)
                        if current_adj + delta + _draw * set_bonus_pct / 100.0 > power_cap_adj:
                            continue
                    if delta > best_delta:
                        best_delta = delta
                        best_remove = [M_pair, M_filler]
                        best_add = [ca, cb, z]
                        best_extra = {"type": "F"}

    if best_delta <= 0.0:
        return None

    return best_delta, best_remove, best_add, best_extra


def apply_swap(placed: list[Miner],
               inv_pool: dict[str, dict],
               remove: list[Miner],
               add_entries: list[dict],
               miners_db: dict[str, dict]) -> list[Miner]:
    """
    Return a new placed list with `remove` replaced by miners from `add_entries`.
    Updates inv_pool counts in-place (removed from inventory, returned to inventory).
    """
    # Determine slot position for the first replacement miner
    first = remove[0]
    new_placed = [m for m in placed if m not in remove]

    for i, entry in enumerate(add_entries):
        # Consume from inventory
        key = (entry["name"].lower(), entry.get("rarity", "common"))
        inv_pool[key]["count"] -= 1
        if inv_pool[key]["count"] == 0:
            del inv_pool[key]

        cells = entry["cells"]
        slot_idx = first.slot_idx
        pos_in_slot = i if cells == 1 else 0
        new_m = Miner(
            entry["name"],
            entry["power_th"],
            entry["bonus_pct"],
            cells,
            entry.get("rarity"),          # carry actual rarity from inventory entry
            first.room_idx, first.rack_idx, slot_idx, pos_in_slot,
        )
        new_placed.append(new_m)

    # Return removed miners to inventory
    for m in remove:
        key = (m.name.lower(), m.rarity or "common")
        if key in inv_pool:
            inv_pool[key]["count"] += 1
        else:
            inv_pool[key] = {
                "name":      m.name,
                "rarity":    m.rarity or "common",
                "count":     1,
                "power_th":  m.power_th,
                "bonus_pct": m.bonus_pct,
                "cells":     m.cells,
            }

    return new_placed


# ---------------------------------------------------------------------------
# Swap chain collapsing
# ---------------------------------------------------------------------------

def _diff_slot_entries(orig_ms: list["Miner"], add_ms: list["Miner"]) -> tuple[list["Miner"], list["Miner"]]:
    """
    Drop (name, rarity) pairs common to both orig_ms and add_ms — e.g. the
    untouched member of a 1-cell pair-slot whose partner was swapped — so the
    returned lists only reflect what actually changed in this slot.
    """
    key = lambda m: (m.name.lower(), m.rarity or "common")
    common = Counter(key(m) for m in orig_ms) & Counter(key(m) for m in add_ms)

    remaining = Counter(common)
    orig_changed = []
    for m in orig_ms:
        if remaining[key(m)] > 0:
            remaining[key(m)] -= 1
            continue
        orig_changed.append(m)

    remaining = Counter(common)
    add_changed = []
    for m in add_ms:
        if remaining[key(m)] > 0:
            remaining[key(m)] -= 1
            continue
        add_changed.append(m)

    return orig_changed, add_changed


def compute_swaps(
    original: list[Miner],
    final: list[Miner],
    set_groups: list[dict] | None = None,
    applied_steps: list[tuple[tuple[int, int, int], float]] | None = None,
) -> list[dict]:
    """
    Diff original vs final and produce one entry per changed physical pair-slot.

    Each returned dict contains:
      room, rack, slot      — 1-based location (slot = pair-slot index)
      rack_positions        — 0-based miner indices within the rack list
      remove                — names of miners to take out
      add                   — names of miners to put in
      delta_eff             — effective-power gain for this swap (Th/s)

    applied_steps: ordered (slot_key, delta) pairs as actually applied by the
    optimizer loop, where slot_key = (room_idx, rack_idx, slot_idx) and delta
    is the marginal effective-power gain find_best_swap reported at the time
    that step was taken. When provided, delta_eff for each changed slot is the
    sum of the deltas actually applied there — the real per-slot contribution
    to the total gain, independent of slot iteration order. (Re-deriving
    delta_eff by replaying slot changes in sorted order can misattribute
    bonus-dedup effects — e.g. whichever slot is processed first "claims" a
    shared bonus_pct — leaving other slots showing artificial losses even
    though the overall plan is a net gain.)

    If applied_steps is None, falls back to replaying changes in sorted-slot
    order and measuring total_power() before/after each (legacy behaviour).
    """
    orig_by_slot: dict[tuple, list[Miner]] = {}
    for m in original:
        k = (m.room_idx, m.rack_idx, m.slot_idx)
        orig_by_slot.setdefault(k, []).append(m)

    final_by_slot: dict[tuple, list[Miner]] = {}
    for m in final:
        k = (m.room_idx, m.rack_idx, m.slot_idx)
        final_by_slot.setdefault(k, []).append(m)

    # Identify changed pair-slots (by miner name set)
    all_keys = set(orig_by_slot) | set(final_by_slot)
    changed_keys = sorted(
        k for k in all_keys
        if sorted(m.name for m in orig_by_slot.get(k, [])) !=
           sorted(m.name for m in final_by_slot.get(k, []))
    )

    swaps: list[dict] = []

    if applied_steps is not None:
        slot_deltas: dict[tuple, float] = {}
        for slot_key, delta in applied_steps:
            slot_deltas[slot_key] = slot_deltas.get(slot_key, 0.0) + delta

        for slot_key in changed_keys:
            room_i, rack_i, slot_i = slot_key
            orig_ms = orig_by_slot.get(slot_key, [])
            add_ms  = final_by_slot.get(slot_key, [])
            disp_orig, disp_add = _diff_slot_entries(orig_ms, add_ms)
            swaps.append({
                "room":           room_i + 1,
                "rack":           rack_i + 1,
                "slot":           slot_i + 1,
                "rack_positions": sorted(m.miner_rank for m in disp_orig),
                "remove":         [{"name": m.name, "rarity": m.rarity or "common"} for m in disp_orig],
                "add":            [{"name": m.name, "rarity": m.rarity or "common"} for m in disp_add],
                "delta_eff":      round(slot_deltas.get(slot_key, 0.0), 1),
            })
        return swaps

    # Legacy fallback: apply each physical swap sequentially in sorted-slot
    # order, measuring marginal delta each time.
    current = list(original)
    for slot_key in changed_keys:
        room_i, rack_i, slot_i = slot_key
        orig_ms = orig_by_slot.get(slot_key, [])
        add_ms  = final_by_slot.get(slot_key, [])

        _, _, eff_before = total_power(current, set_groups)
        remove_ids = {id(m) for m in current
                      if (m.room_idx, m.rack_idx, m.slot_idx) == slot_key}
        current = [m for m in current if id(m) not in remove_ids] + add_ms
        _, _, eff_after = total_power(current, set_groups)

        disp_orig, disp_add = _diff_slot_entries(orig_ms, add_ms)
        swaps.append({
            "room":           room_i + 1,
            "rack":           rack_i + 1,
            "slot":           slot_i + 1,
            "rack_positions": sorted(m.miner_rank for m in disp_orig),
            "remove":         [{"name": m.name, "rarity": m.rarity or "common"} for m in disp_orig],
            "add":            [{"name": m.name, "rarity": m.rarity or "common"} for m in disp_add],
            "delta_eff":      round(eff_after - eff_before, 1),
        })
    return swaps


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(dry_run: bool = False, use_max: bool = False, use_min: bool = False,
         add_delta: float | None = None) -> None:
    # Remove any stale swap plan from a previous run so Phase 12 only fires
    # when this run actually produces swaps.
    _swaps_path = _ROOT / "data/optimizer_swaps.json"
    if _swaps_path.exists():
        _swaps_path.unlink()

    print("Loading data...")
    miners_db  = load_miners_data()
    inv_list   = load_inventory()
    rooms      = load_all_rooms()

    if not rooms:
        print("No placed_room*.json files found. Run main.py first.")
        return
    if not inv_list:
        print("inventory.json not found or empty. Run main.py first.")
        return

    locked_set = load_locked()
    set_groups = load_set_groups()

    # Miners that belong to a set group are NOT hard-locked.
    # Locking is used as a UI mechanism to define which miners are set members;
    # the optimizer must still be free to swap them out when the set bonus doesn't
    # justify keeping them.  Remove set members from the locked set so the
    # optimizer can evaluate them on merit (raw power + whatever set bonus applies).
    if locked_set and set_groups:
        _raw_locked = json.loads(LOCKED_JSON.read_text(encoding="utf-8"))
        _set_member_keys: set[tuple[int, int, str]] = {   # (room_idx, rack_idx, name_lower)
            (sg["room"] - 1, sg["rack"], n.lower())
            for sg in set_groups
            for n in sg.get("member_names", [])
        }
        locked_set = {
            (e["room"] - 1, e["rack"], e["miner_idx"])
            for e in _raw_locked
            if (e["room"] - 1, e["rack"], e["name"].lower()) not in _set_member_keys
        }

    if locked_set:
        print(f"Loaded {len(locked_set)} hard-locked miner(s) from {LOCKED_JSON}")
    if set_groups:
        _n_set_members = sum(len(sg.get("member_names", [])) for sg in set_groups)
        print(f"Loaded {len(set_groups)} set group(s) ({_n_set_members} member miner(s)) — swappable by optimizer")

    original_placed = build_state(rooms, miners_db, locked_set)
    inv_pool = build_inventory_pool(inv_list, miners_db)

    raw0, bonus0, eff0 = total_power(original_placed, set_groups)
    set_pct_0, set_raw_0 = (
        set_group_bonus([m.name.lower() for m in original_placed], set_groups)
        if set_groups else (0.0, 0.0)
    )
    set_bonus = load_set_bonus()

    print(f"\nCurrent state:")
    print(f"  Placed miners : {len(original_placed)}")
    print(f"  Raw power     : {raw0:>12,.1f} Th/s")
    print(f"  Miner bonus   : {bonus0:>12.2f} %")
    if set_groups:
        pnames0 = [m.name.lower() for m in original_placed]
        for sg in set_groups:
            mbrs   = {n.lower() for n in sg.get("member_names", [])}
            cnt    = sum(1 for n in pnames0 if n in mbrs)
            active = sum(1 for t in sg.get("thresholds", []) if cnt >= (t.get("min_members") or t.get("count", 0)))
            print(f"  Set '{sg['name']}': {cnt}/{len(mbrs)} members, "
                  f"{active} tier(s) active")
        if set_pct_0:
            print(f"  Set pct bonus : {set_pct_0:>12.2f} %")
        if set_raw_0:
            print(f"  Set raw bonus : {set_raw_0:>12,.1f} Th/s")
    # Recompute effective from the exact components we show so printed
    # "Computed bonus" matches the value used to calculate the displayed
    # effective power (avoids small-formatting mismatch).
    computed_bonus0 = bonus0 + set_pct_0
    eff0_display = raw0 * (1.0 + computed_bonus0 / 100.0) + set_raw_0
    print(f"  Effective     : {eff0_display:>12,.1f} Th/s")

    set_bonus = _prompt_set_bonus(raw0, bonus0 + set_pct_0, set_bonus)
    adj_total_pct0 = bonus0 + set_pct_0 + set_bonus
    adj0 = raw0 * (1.0 + adj_total_pct0 / 100.0) + set_raw_0
    if set_bonus != 0.0:
        print(f"  Adj total pct : {adj_total_pct0:>10.2f} %  "
              f"(manual offset: {set_bonus:+.2f}%)")
        print(f"  Adjusted eff  : {adj0:>12,.1f} Th/s")
    print()

    # If running in --max mode, ask the user for the current effective power
    # shown in-game.  This may include temporary/external sources (rack power,
    # games, etc.).  We treat the difference between the reported value and our
    # calculated adjusted effective as a fixed external offset when aiming for
    # the --max cap: swaps are still evaluated using the calculated internal
    # effective values, but the target cap used by the optimizer is reduced by
    # this offset so the overall in-game total remains within the user's limit.
    reported_eff: float | None = None
    external_offset: float = 0.0
    if use_max or add_delta is not None:
        _reason = "--max" if use_max else "--add"
        print(f"  Since {_reason} was requested, enter the CURRENT effective power shown in-game (Ph/s).")
        print("  This may include temporary/extra sources (rack power, games).")
        print(f"  (Calculated: {fmt_ph(adj0)})")
        reported_eff = prompt_reported_ph(adj0)
        if reported_eff is not None:
            external_offset = reported_eff - adj0
            if abs(external_offset) > 0.01:
                print(f"  Note: reported effective differs from calculated adjusted effective by {external_offset / PH:+,.3f} Ph/s.")
                print("  The optimizer will treat this difference as a fixed external offset when aiming for --max;")
                print("  swaps will still be evaluated using the calculated internal effective power.")

    print(f"Inventory      : {sum(e['count'] for e in inv_pool.values())} miners "
          f"({len(inv_pool)} unique)\n")

    # ── Power target prompts (--max / --min flags) ────────────────────────
    power_cap: float | None = None
    power_floor: float | None = None

    if use_min:
        print("  Enter the MINIMUM power you need to reach (Ph/s).")
        print("  If no configuration can achieve this, no output will be shown.")
        power_floor = prompt_ph("Min")

    if add_delta is not None:
        _base = reported_eff if reported_eff is not None else adj0
        power_cap = _base + add_delta
        print(f"  --add {fmt_ph(add_delta)} requested — target capped at "
              f"{fmt_ph(power_cap)} (current {fmt_ph(_base)} + {fmt_ph(add_delta)}).")
    elif use_max:
        print("  Enter the MAXIMUM power you want to achieve (Ph/s).")
        print("  The optimizer will get as close as possible without going over.")
        power_cap = prompt_ph("Max")

    # Compute the optimizer's internal cap target. If the user supplied a
    # reported effective power earlier, treat the difference between that and
    # our calculated adjusted effective as a fixed external offset: the
    # optimizer will aim at `power_cap_adj = power_cap - external_offset`.
    power_cap_adj: float | None = None
    if power_cap is not None:
        if external_offset:
            power_cap_adj = power_cap - external_offset
            print(f"  Adjusted optimizer max target: {power_cap_adj:,.1f} Th/s "
                  f"(original {power_cap:,.1f} minus reported delta {external_offset:+.1f})")
        else:
            power_cap_adj = power_cap

    if power_floor is not None and power_cap is not None:
        if power_floor > power_cap:
            print(f"\n  [!] --min ({power_floor:,.1f}) is greater than --max ({power_cap:,.1f}) — aborting.")
            return {"current_power_adj": adj0, "optimizer_swaps": [],
                    "note": "ABORTED: --min is greater than --max."}
        if power_floor == power_cap:
            print(f"  [!] --min and --max are equal — the optimizer will target exactly {power_cap:,.1f} Th/s.")

    if power_cap is not None and adj0 > power_cap:
        print(f"\n  [!] Current power ({adj0:,.1f} Th/s) already exceeds the --max cap "
              f"({power_cap:,.1f} Th/s).")
        print("  The optimizer cannot reduce power. No swaps will be suggested.")
        if power_floor is not None and adj0 >= power_floor:
            print(f"  Current configuration already satisfies the range "
                  f"[{power_floor:,.1f}, {power_cap:,.1f}] Th/s.")
        return {"current_power_adj": adj0, "optimizer_swaps": [],
                "note": "No swaps: current power already exceeds the --max cap."}


    placed = list(original_placed)
    iteration = 0
    current_adj = adj0
    applied_steps: list[tuple[tuple[int, int, int], float]] = []

    while True:
        result = find_best_swap(placed, inv_pool, rooms, miners_db, set_groups,
                    power_cap_adj=power_cap_adj,
                    current_adj=current_adj,
                    set_bonus_pct=set_bonus)
        if result is None:
            if power_cap is not None and iteration > 0:
                print("No further improvements found within the power cap.")
            elif iteration == 0:
                pass  # handled below
            else:
                print("No further improvements found.")
            break
        delta, remove, add_entries, extra = result
        add_names = ", ".join(e["name"] for e in add_entries)
        rem_names = ", ".join(m.name for m in remove)
        print(f"  Swap {iteration+1}: remove [{rem_names}]  +{delta:,.1f} Th/s")
        print(f"           add    [{add_names}]")
        if extra is not None and extra.get("type") == "F":
            # add_entries[:2] (1-cell pair) -> remove[0]'s freed slot
            # add_entries[2:] (2-cell)      -> remove[1]'s freed slot
            m_pair, m_filler = remove
            ca, cb, z = add_entries
            delta_pair = _delta_power(
                placed, [m_pair],
                [ca["name"], cb["name"]], [ca["power_th"], cb["power_th"]],
                [ca["bonus_pct"], cb["bonus_pct"]], [ca["rarity"], cb["rarity"]],
                set_groups=set_groups,
            )
            delta_filler = _delta_power(
                placed, [m_filler],
                [z["name"]], [z["power_th"]], [z["bonus_pct"]], [z["rarity"]],
                set_groups=set_groups,
            )
            applied_steps.append(((m_pair.room_idx, m_pair.rack_idx, m_pair.slot_idx), delta_pair))
            applied_steps.append(((m_filler.room_idx, m_filler.rack_idx, m_filler.slot_idx), delta_filler))
            placed = apply_swap(placed, inv_pool, [m_pair], [ca, cb], miners_db)
            placed = apply_swap(placed, inv_pool, [m_filler], [z], miners_db)
        else:
            applied_steps.append(((remove[0].room_idx, remove[0].rack_idx, remove[0].slot_idx), delta))
            placed = apply_swap(placed, inv_pool, remove, add_entries, miners_db)
        # Update current adjusted power for cap tracking
        _raw_c, _bon_c, _ = total_power(placed, set_groups)
        _spc, _sre = (set_group_bonus([m.name.lower() for m in placed], set_groups)
                      if set_groups else (0.0, 0.0))
        current_adj = _raw_c * (1.0 + (_bon_c + _spc + set_bonus) / 100.0) + _sre
        iteration += 1

    if iteration == 0:
        print("Room is already optimal given available inventory.")
        if power_floor is not None and adj0 < power_floor:
            print(f"\n  No configuration found that reaches the minimum power of "
                  f"{power_floor:,.1f} Th/s.")
            print(f"  Best achievable (current): {adj0:,.1f} Th/s")
            return {"current_power_adj": adj0, "optimizer_swaps": [],
                    "note": f"Minimum of {power_floor:,.1f} Th/s NOT reachable."}
        return {"current_power_adj": adj0, "optimizer_swaps": [],
                "note": "No swaps: room is already optimal."}

    raw1, bonus1, eff1 = total_power(placed, set_groups)
    gain = eff1 - eff0
    set_pct_1, set_raw_1 = (
        set_group_bonus([m.name.lower() for m in placed], set_groups)
        if set_groups else (0.0, 0.0)
    )
    adj_total_pct1 = bonus1 + set_pct_1 + set_bonus
    adj1 = raw1 * (1.0 + adj_total_pct1 / 100.0) + set_raw_1

    # ── --min floor check ─────────────────────────────────────────────────
    if power_floor is not None and adj1 < power_floor:
        cap_msg = (f" within the cap of {power_cap:,.1f} Th/s"
                   if power_cap is not None else "")
        print(f"\n  No configuration found{cap_msg} that reaches the minimum power "
              f"of {power_floor:,.1f} Th/s.")
        print(f"  Best achievable: {adj1:,.1f} Th/s")
        return {"current_power_adj": adj0, "optimizer_swaps": [],
                "note": f"Minimum of {power_floor:,.1f} Th/s NOT reachable "
                        f"(best achievable {adj1:,.1f} Th/s) - no plan shown."}

    gain_str     = f"+{gain:,.1f}"         if gain >= 0 else f"{gain:,.1f}"
    adj_gain_str = f"+{adj1 - adj0:,.1f}"  if adj1 >= adj0 else f"{adj1 - adj0:,.1f}"
    print(f"\nOptimised state:")
    print(f"  Raw power     : {raw1:>12,.1f} Th/s  (was {raw0:,.1f})")
    print(f"  Miner bonus   : {bonus1:>12.2f} %  (was {bonus0:.2f}%)")
    print(f"  Effective     : {eff1:>12,.1f} Th/s  ({gain_str})")
    if set_bonus != 0.0 or set_groups:
        print(f"  Adj total pct : {adj_total_pct1:>10.2f} %  "
              f"(was {adj_total_pct0:.2f}%, manual offset: {set_bonus:+.2f}%)")
        print(f"  Adj effective : {adj1:>12,.1f} Th/s  ({adj_gain_str})")
        if use_max and 'reported_eff' in locals() and reported_eff is not None:
            # Compute actual effective values including the external offset the
            # user reported. Show the optimizer's adjusted effective plus that
            # offset, and the delta relative to the initial actual adjusted.
            actual_adj0 = adj0 + external_offset
            actual_adj1 = adj1 + external_offset
            actual_gain = actual_adj1 - actual_adj0
            actual_gain_str = f"+{actual_gain:,.1f}" if actual_gain >= 0 else f"{actual_gain:,.1f}"
            print(f"  Actual effective: {actual_adj1:>12,.1f} Th/s  ({actual_gain_str})")
            print(f"  (Reported includes external offset {external_offset:+,.1f} Th/s)")

    # Collapse chains → minimal physical swaps
    swaps = compute_swaps(original_placed, placed, set_groups, applied_steps)
    print(f"\n=== {len(swaps)} physical swap(s) to make ===")
    for idx, s in enumerate(swaps, 1):
        rem   = " + ".join(f"{e['name']} ({e['rarity']})" for e in s["remove"])
        add   = " + ".join(f"{e['name']} ({e['rarity']})" for e in s["add"])
        d     = s["delta_eff"]
        d_str = f"+{d:,.1f}" if d >= 0 else f"{d:,.1f}"
        print(f"  [{idx}] Room {s['room']}  Rack {s['rack']}  Positions {s['rack_positions']}:")
        print(f"    Remove : {rem}")
        print(f"    Add    : {add}")
        print(f"    Gain   : {d_str} Th/s")

    # Save swap plan for the visualiser
    _swaps_path.write_text(
        json.dumps(swaps, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\nSwap plan saved → {_swaps_path}")
    # final_power_adj = the "Adj effective" printed above (includes the manual set-bonus
    # offset); per-swap delta_eff values do NOT, so totals must use this instead of summing them.
    return {"current_power_adj": adj0, "final_power_adj": adj1,
            "optimizer_swaps": swaps, "note": ""}


if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    _add_delta = None
    if "--add" in sys.argv:
        _idx = sys.argv.index("--add")
        try:
            _add_delta = parse_ph_number(sys.argv[_idx + 1]) * PH
        except (IndexError, ValueError):
            print("  [!] --add requires a numeric Ph/s value — ignoring.")
    main(dry_run=dry, use_max="--max" in sys.argv, use_min="--min" in sys.argv,
         add_delta=_add_delta)
