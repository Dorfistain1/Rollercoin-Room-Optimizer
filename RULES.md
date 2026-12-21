# RollerCoin game rules (as encoded by the optimizer)

These are the in-game mechanics the optimizer's swap logic depends on.
If a suggested swap looks wrong or a power total doesn't add up, check here
first — the bug is usually a mismatch between one of these rules and what
the code actually does.

## Bonus deduplication

Each miner's `bonus_pct` is a % boost applied once to your account's total
raw power. The boost from a given miner is only counted ONCE no matter how
many copies you own or which room/rack they sit in — owning 5 copies of the
same miner does not give 5x its bonus.

"Same miner" for this rule means **same name AND same rarity**. Two
`common` "HamsterPass" cards dedup to a single bonus contribution. A
`common` "HamsterPass" and an `uncommon` "HamsterPass" do NOT dedup — they
are different cards (different `bonus_pct`), and both contribute.

Dedup is global across the whole account, not per-room or per-rack —
placing duplicates in different rooms changes nothing.

Implementation: `total_power()` / `_delta_power()` in `app/optimizer.py`,
keyed by `(name.lower(), rarity or "common")`.

## Rack / shelf model

Each rack is a sequence of pair-slots ("shelves"). Racks are always fully
packed, so total cells per rack is always even. A pair-slot holds either
one 2-cell miner, or a pair of 1-cell miners. 1-cell miners are paired
GLOBALLY within a rack, two at a time, in list-encounter order
(1st-with-2nd, 3rd-with-4th, ...) — regardless of whether 2-cell miners sit
between them in the rack's original list.

Implementation: `build_state()` in `app/optimizer.py`. Each miner's cell
size (1 or 2) comes from `miners/miners_data.json` (`"cells"` field,
defaults to 2 if unknown) — see `miner_cells()`.

## Effective power formula

Account power is computed as:

```
effective = raw_power * (1 + (miner_bonus_pct + set_pct) / 100) + set_raw_th
```

- `raw_power` — sum of every placed miner's `power_th`.
- `miner_bonus_pct` — sum of deduped miner `bonus_pct` values (see "Bonus
  deduplication" above).
- `set_pct` / `set_raw_th` — extra contributions from set-group thresholds
  (see "Set-group bonuses" below). `set_raw_th` is added AFTER the
  multiplication, so it is NOT scaled by the bonus %.

Implementation: `total_power()` in `app/optimizer.py`.

## Set-group bonuses

A "set group" is a user-defined collection of miner names (`member_names`)
tied to a rack, with one or more thresholds of the form `{min_members,
type, value}`.

For each set group:
- Count how many currently-placed miners match `member_names` by name.
  Duplicates count independently here — this count is NOT deduped the way
  `bonus_pct` is (owning 3 copies of a set member counts as 3, not 1).
- For EVERY threshold where `count >= min_members`, ADD `value` to the
  result — `type == "pct"` adds to `set_pct` (multiplicative bonus %),
  anything else (`"raw_th"`) adds to `set_raw_th` (flat Th/s, added after
  the bonus-% multiplication).
- If multiple thresholds are satisfied at once, ALL of them apply
  (cumulative) — not just the highest one.

Implementation: `set_group_bonus()` in `app/optimizer.py`.

### Set members are not hard-locked

Locking a miner is also used as the UI mechanism for marking it as a set
member (see `select_sets.py`). But during optimization, any miner that
belongs to a set group's `member_names` is removed from the hard-locked set
before swaps are evaluated — the optimizer must stay free to swap a set
member out if the set bonus doesn't justify keeping it in place.

Implementation: `main()` in `app/optimizer.py` (filters `locked_set` against
`set_groups[*].member_names` before calling the optimizer loop).

## Merging miners (rarity upgrades)

Two miners with the same name AND the same rarity (combined across placed
rooms + inventory) can be merged into ONE miner of the next rarity tier.
Rarity tiers, low to high: `common -> uncommon -> rare -> epic -> legendary
-> unreal`. `unreal` is the top tier and cannot be merged further.

A merge costs RLT plus a fixed set of parts (fan / wire / hashboard at
specific levels and quantities) — both depend on the miner and the target
rarity, fetched from the minaryganar.com API and cached in
`data/merge_costs.json`.

"Efficiency" of a merge is defined as:

```
efficiency = (to_power_th - from_power_th) / rlt_cost   # Th/s gained per RLT
```

When a placed miner is consumed as a merge source, it's replaced in-room by
an `"[empty]"` placeholder (power 0.001, same cell size) so the slot stays
structurally valid and the optimizer can later fill it.

Implementation: `app/merge_planner.py` (`build_merge_pool`,
`determine_efficiency_threshold`, `select_merges`); rarity ladder is
`RARITIES` in `app/scrape_miners.py`.

## Rack bonuses are not modeled

The in-game "rack bonus" (extra % power some racks/rooms grant their
contents) is NOT computed by this tool — see README "Known limitations".
To compensate, the user can enter the TOTAL bonus % shown in-game; the
difference between that and the computed `miner_bonus_pct` is stored as a
manual offset (`data/set_bonus.json`, `set_bonus_pct`) and added into
`set_pct` in the effective-power formula above.

Implementation: `load_set_bonus()` / `save_set_bonus()` /
`_prompt_set_bonus()` in `app/optimizer.py`.

## Output rules

**FINAL TOTALS is always the last thing printed.** Whatever flags were used
(none, `--max`, `--min`, `--add`, `--merge`, or any mix), and even when the run
aborts or finds nothing, `app/main.py` prints the `FINAL TOTALS` block as the
very last output of the program, after the swap visualisation and the HTML
cleanup. The user must never have to scroll up to find it. If the run was
aborted or a target was not reachable, a `NOTE:` line inside the block says why.

Each optimizer path (`optimizer.main`, `merge_planner.run_merge_planning`)
therefore returns a dict with `current_power_adj`, `optimizer_swaps` and a
`note`; new code paths must do the same rather than a bare `return`.

