# RollerCoin Room Builder

Scrapes your [RollerCoin](https://rollercoin.com/?r=kyaf3h0b) rooms from saved HTML pages, visualises every rack, and runs a greedy optimizer to suggest the best miner swaps — no screenshots, no OCR, no detectable interaction with the game.

| Script | Purpose |
|---|---|
| `app/main.py` | **Start here.** Runs the full pipeline in one command. |
| `app/parse_room.py` | Parses room HTML pages into structured rack JSON. |
| `app/scrape_miners.py` | Fetches miner data and images from [minaryganar.com](https://minaryganar.com). |
| `app/visualize_room.py` | Renders rack JSON into PNG images. |
| `app/optimizer.py` | Greedy optimizer — finds the best inventory swaps to maximise power. |
| `app/merge_planner.py` | Merge planner — finds optimal merges within an RLT budget and combines the result with the swap plan. |
| `app/vis_swaps.py` | Renders the swap plan as an annotated room image. |
| `app/select_locked.py` | UI to mark miners as belonging to a set rack (used by the set-group step). |
| `app/select_sets.py` | UI to define set bonus thresholds for each locked rack. |
| `app/verify_matches.py` | UI to confirm or reject auto-matched miner names. |
| `app/refetch_missing.py` | Re-fetches miners whose power/bonus data is missing. |
| `app/reset.py` | Deletes all generated data and returns the project to a clean state. |
| `app/league_bridge/app.py` | GUI — finds the power needed to "bridge" into your next RollerCoin league(s), per coin — see [League bridge search](#league-bridge-search). |

## Setup
Clone this repository (HTTPS):

```bash
git clone https://github.com/Dorfistain1/Rollercoin-Room-Optimizer.git
cd Rollercoin-Room-Optimizer
```

Or clone with SSH (if you have SSH keys set up):

```bash
git clone git@github.com:Dorfistain1/Rollercoin-Room-Optimizer.git
cd Rollercoin-Room-Optimizer
```

Download as ZIP from GitHub (via browser): open the repo page and choose **Code → Download ZIP**, or via command line:

```bash
curl -L -o repo.zip https://github.com/Dorfistain1/Rollercoin-Room-Optimizer/archive/refs/heads/main.zip
unzip repo.zip
```

After cloning/opening the folder, install dependencies:

```bash
pip install -r requirements.txt
```

If you want to use the [league bridge search](#league-bridge-search) tool, also install its headless browser once:

```bash
python -m playwright install chromium
```


## Quick start

### 1 — Save your room pages from the browser

1. Open your RollerCoin room in edit view in Chrome. (The page that looks like this: ![Room page preview](room_edit_view.png))
2. Press `Ctrl+S` (or `Cmd+S` on Mac) to save the page as HTML. Save the file directly into a folder named `html_page/`.
3. Repeat for each room.

> Filenames don't matter — rooms are numbered in alphabetical order of filename.

### 1b — Save your inventory pages

1. Open your RollerCoin room in edit view in a browser and open the inventory (miners) tab.
   ![Inventory page preview](inventory_preview.png)

2. Sort by `Power` or `Bonus` (High to Low).
3. Press `Ctrl+S` (or `Cmd+S` on Mac) to save the inventory page into `html_page/`.
4. Scroll right until the loading icon appears
   ![Inventory loading icon preview](inventory_loading_icon.png)
5. save again to capture the next chunk. Repeat as needed.
6. Repeat for the other sort order if you want both views (recommended).

> Saving the first two pages per sort order is usually enough.

**How the pipeline detects inventory pages:** if your rooms are all unique it figures it out automatically. If you have pages that might be ambiguous (very unlikely), name inventory files with a `power` or `bonus` prefix (e.g. `power1.html`, `bonus.html`) to force the classification.

### 1c — (Optional) Save a 1-cell-only inventory page

This is **totally optional and usually not needed**. It can help in edge cases where the optimizer struggles to fill leftover 1-cell gaps, because it gives it an explicit pool of only 1-cell miners to choose from.

1. Open the inventory modal and **filter for 1-cell miners only** (use the game's cell-count filter).
2. Sort by `Power` or `Bonus` (High to Low).
3. Save the page into `html_page/` and **name it using the 1-cell convention**:

| Sorted by | Filename examples |
|---|---|
| Power | `power1cell.html`, `power1cell1.html`, `power1cell2.html` … |
| Bonus | `bonus1cell.html`, `bonus1cell1.html`, `bonus1cell2.html` … |

> The pipeline detects these files automatically by name, validates that every miner inside is actually 1 cell, and saves the result to `data/inventory_1cell.json`.
> A warning is printed for any miner found to occupy more than 1 cell — check your filter if that happens.

### 2 — Run

```bash
python app/main.py
```

#### Optional flags

| Flag | Purpose |
|---|---|
| `--max` | After entering your current in-game bonus, you are also asked for a **maximum power target** (Ph/s). The optimizer will only apply swaps that keep your total adjusted power at or below that value — useful for staying at the top of a league tier rather than overshooting into the next one. |
| `--add <PH>` | Add **up to** this much power (Ph/s) via swaps, never more. Same idea as `--max`, but you give a *delta* instead of an absolute target — the optimizer reads your current power itself and caps the target at `current + <PH>`, so you don't have to do that addition by hand. Mutually exclusive with `--max`. |
| `--min` | You are asked for a **minimum power target** (Ph/s). If even the fully-optimised configuration cannot reach that value, no swap output is shown and you get a "not reachable" message instead. |
| `--merge <RLT>` | Enable **merge planning** with the given RLT budget. Plans placement **without merges first** (free). Merges are only considered when a `--min`/`--max`/`--add` target is not reached that way, and then only the fewest merges that reach it are used. With no target given, every merge within budget is used. Requires `parts.html` in `html_page/` (see [Merge planning](#merge-planning) below). |
| `--merge -1` | Same as above, but **ignores RLT cost** entirely — merges are only limited by owned parts, the efficiency threshold, and gain > 0. |

`--max`/`--add` and `--min` can be used together to define a target range. The optimizer will maximise power up to the `--max`/`--add` cap and then verify the result is at or above `--min`. If `--min` is above that cap the pipeline rejects the range and exits early.

**Example — stay in your current league:**

```bash
python app/main.py --max
# Prompts: "Max (Ph/s) > 850"  (e.g., league top is 850 Ph/s)
```

**Example — add a fixed amount of power without doing the math:**

```bash
python app/main.py --add 100
# Reads current power itself, caps swaps at current + 100 Ph/s — never over
```

**Example — check if a league tier is reachable:**

```bash
python app/main.py --min
# Prompts: "Min (Ph/s) > 500"  (e.g., need 500 Ph/s to enter a league)
```

**Example — target a specific range:**

```bash
python app/main.py --min --max
# Prompts: "Min > 700000"  then  "Max > 850000"
```

> All power prompts and `--add` take **Ph/s** (1 Ph/s = 1000 Th/s); the optimizer's printed output stays in Th/s. The values refer to the *adjusted* effective power that already includes your manual set-bonus offset.

The pipeline runs automatically:

| Phase | What happens |
|---|---|
| 1 | Classifies each `.html` in `html_page/` as room or inventory |
| 2 | Parses room pages → `data/placed_room*.json` |
| 3 | Downloads missing room miner images + stats |
| 4 | Re-parses rooms with fresh data for accurate names |
| 5–7 | Merges inventory pages, downloads missing inventory miners, saves `data/inventory.json` |
| 7b | *(optional)* Validates 1-cell inventory pages, saves `data/inventory_1cell.json` |
| 8 | Renders each room → `vis/room*.png` |
| 9 | Opens verification UI for any unconfirmed miner name matches |
| 10 | Opens UI to mark miners that belong to a set rack |
| 10.5 | Opens UI to define set bonus thresholds for each locked rack |
| 11 | Runs the optimizer (or merge planner if `--merge` was given), saves swap plan |
| 12 | Renders swap plan → `output/swaps_room*.png` (skipped if no swaps found) |
| 13 | Cleans up `_files/` folders left by the browser in `html_page/` |

Final swap visualizations are written to `output/swaps_room*.png` (one file per room). Open the `output/` folder to view the rendered swap plans after the pipeline completes.

---

## Output

| Path | Description |
|---|---|
| `data/placed_room*.json` | Rack-grouped miner data per room |
| `data/inventory.json` | Merged inventory sorted by power |
| `data/inventory_1cell.json` | *(optional)* 1-cell-only inventory, validated and sorted |
| `data/optimizer_swaps.json` | Swap plan produced by the optimizer |
| `data/locked.json` | List of miners marking set racks |
| `data/set_groups.json` | Set bonus thresholds per rack |
| `data/match_log.json` | Verified miner name mappings |
| `data/merge_plan.json` | *(--merge)* Combined merge steps + swap plan |
| `data/merge_costs.json` | *(--merge)* Cached API merge costs per miner |
| `data/parts.json` | *(--merge)* Parsed owned-parts counts |
| `vis/room*.png` | Rendered room visualizations |
| `output/swaps_room*.png` | Swap plan visualizations |
| `output/merge_steps.png` | *(--merge)* Visual merge step chart |
| `miners/<Name>.<ext>` | Downloaded miner images |
| `miners/miners_data.json` | Miner stats (power / bonus per rarity) |

### Room visualization

Each column is one rack. Miners are stacked top-to-bottom, racks left-to-right in game order. Rarity badges appear top-left of each miner cell; power and bonus stats are shown below the image.

### Swap visualization

Each swap is outlined in a unique colour with a numbered badge. The legend strip below the room shows the miner(s) being removed → the miner(s) being added, alongside the effective-power gain. Swaps that change slot size (2-cell ↔ pair) show a **place PAIR** or **place 2-CELL** hint.

### Optimizer — set bonus offset

After showing the current state the optimizer asks for the actual total bonus % shown in-game. Enter it once and the offset is saved to `data/set_bonus.json` and reused on every subsequent run.

### Set groups

Miners marked in Phase 10 are treated as potential set members, not as hard-locked miners. The optimizer is free to swap them out if they don't justify their slots individually. Phase 10.5 lets you define per-rack thresholds: e.g. "if ≥ 4 members are placed, add +15% bonus". The optimizer uses these thresholds when scoring swaps so it keeps the set together when the bonus outweighs the individual power cost.

---

## Merge planning

Merging two identical miners (same name + rarity) in-game produces one miner of the next rarity tier. The merge fee (RLT) and parts required vary per miner and are fetched automatically from minaryganar.com.

### 1 — Save your parts inventory page

1. Open `https://rollercoin.com/storage` in your browser.
2. Press `Ctrl+S` to save the page as HTML.
3. Save it into `html_page/` as `parts.html` (or any filename — the pipeline detects it by content).

### 2 — Run with a budget

```bash
python app/main.py --merge 15.0
# Prompts: efficiency threshold  (Ph/s gained per RLT spent)
#          then set-bonus offset (same as normal run)
```

Pass `-1` instead of a budget to ignore RLT cost entirely — merges are then
only limited by owned parts, the efficiency threshold, and gain > 0:

```bash
python app/main.py --merge -1
```

The pipeline will:

1. Parse your owned parts from `parts.html`.
2. Fetch merge costs from minaryganar.com for every miner that has 2+ copies across your rooms and inventory.
3. Show the efficiency distribution and ask for a minimum threshold — merges below it are skipped.
4. Greedily select the best merges within your RLT and parts budget (or, with `-1`, within parts/efficiency/gain limits only).
5. Run the optimizer on the simulated post-merge state.
6. Print and save a combined **merge + placement plan**, including a final **RLT spent on merges** total.

### Output

| Path | Description |
|---|---|
| `data/merge_plan.json` | Full plan: merge steps + optimizer swaps |
| `data/merge_costs.json` | Cached API merge costs (reused on subsequent runs) |
| `data/parts.json` | Parsed owned-parts counts |
| `output/merge_steps.png` | Visual chart of each merge step with costs and power gains |
| `output/swaps_room*.png` | Placement plan (swaps that require a prior merge are labelled `[MERGE FIRST ⚡]`) |

### Chain merging

The planner handles chain merges automatically. If merging two uncommon miners produces a rare, and you already have another rare of the same type, the planner can then merge the two rares into an epic — all within the same budget run. Chain dependencies are shown in the output and linked in `merge_plan.json` via `depends_on_step`.

---

## League bridge search

RollerCoin's league system creates a sawtooth earnings curve: your MONTHLY $
earnings climb as your power grows, then crossing into a new league resets
the competition (total league power jumps) and your earnings drop — often by
around 50% — even though your power just went up. `app/league_bridge/search.py`
drives [rollercoincalculator.app](https://rollercoincalculator.app/en) headlessly
(via Playwright) to find the minimum power, per coin, where your monthly $
earnings climb back to at least what you're making right now — the "bridge"
point on the other side of the drop. That recovery point isn't always in the
very next league; if that league's own ceiling still isn't enough, the search
keeps going into the one after it.

This is independent of the rest of the pipeline — it doesn't read your rooms
or inventory, it queries the calculator site directly and reports a Th/s
target you can feed into `--min`/`--add` on `app/optimizer.py` by hand.

### Run

```bash
python app/league_bridge/app.py
```

One window: coin checkboxes (pre-checked from your last selection, saved to
`data/coin_selection.json` on every change so future launches don't start
from a blank slate), a current-power field, and a Search button. Progress
prints into the log box as it runs.

When it's done, a bar chart appears: 0% is your current earnings for every
coin. Bars are green at/above your current earnings, red below, gray if a
coin isn't mineable at that power at all, amber if it's confirmed to never
recover — it drops off the calculator for good before it would have caught
back up, so no amount of extra search would help (once a coin vanishes it
never reappears in a higher league) — each labeled with the coin's new value
and the +/- change from baseline.

Every query the search makes already returns every coin's figures for free,
so each bridge found along the way is kept as a **page** you can flip
through with Prev/Next — no need to re-run the search to compare different
power levels while you decide which coin to go for. Browsing starts at the
first bridge found; the last page is the highest of the individual per-coin
bridge powers — the point where every selected coin is at/above its own
baseline *individually*, after the search has already tried extending
anyone who dipped negative there (which can push the target higher and
re-break someone else, so it keeps reconciling until everyone holds or it
gives up). Its label reads "all bridged" only if that fully succeeded;
otherwise "best effort" — flip forward to a still-red or amber coin's own
bridge page to see its optimistic, isolated result instead.

> The calculator site rate-limits its own Fetch button to roughly one query
> every 9-10 seconds, and the search does the same — a run checking a few
> coins across a couple of league boundaries typically takes a few minutes.
> Searching several coins at once doesn't multiply that time: every query
> already returns every coin's figures, so one shared stream of queries
> resolves all of them, and a coin can bridge as a side effect of probing
> another's search. Transient site hiccups (a slow price fetch, a dropped
> toast) are retried automatically; if one still fails repeatedly, the search
> ends early with whatever it already found rather than losing the run.

`select_coins.py` and `search.py` also work standalone from the command line
if you don't want the GUI — `search.py` opens the coin picker for you if
`data/coin_selection.json` doesn't exist yet.

### Output

| Path | Description |
|---|---|
| `data/coin_selection.json` | Coins to search — saved by the GUI, or by `select_coins.py` |
| `data/league_bridge.json` | Per-coin bridge power/league, the shared target power, and every browsable page (power/league + all coins' figures at that point) |

---

## Resetting for a new run

When you want to start fresh with new room saves, run the reset script:

```bash
python app/reset.py
```

This deletes:
- `data/*.json` — parsed rooms, inventory, swap plan, lock list, set groups, match log, set-bonus offset
- `vis/*.png` — room visualizations
- `output/*.png` — swap visualizations
- `html_page/*.html` — saved game pages

**Miner images and `miners/miners_data.json` are kept by default.** Re-downloading all miners every run wastes time when most of your rooms are unchanged — the existing data is reused automatically on the next run.

If you've added many new miners and want a complete wipe, pass `--all`:

```bash
python app/reset.py --all
```

This additionally deletes:
- `miners/` — all downloaded miner images and `miners_data.json`

After resetting, drop your new `.html` pages into `html_page/` and run `python app/main.py` as normal.

---

### placed_room*.json structure

```json
{
  "source_file": "Room1.html",
  "parsed_at": "2026-04-12T10:00:00+00:00",
  "total_placed": 49,
  "racks": [
    [
      { "name": "Energy Amplifier", "slug": "energy_amplifier", "rarity": "common", "slot_size": 2 },
      { "name": "Valhalla's Vault",  "slug": "valhallas_vault",  "rarity": "rare",   "slot_size": 2 }
    ],
    [ ... ]
  ]
}
```

- `racks` — list of racks; each rack is a list of miners in top-to-bottom order.
- `rarity` — read from the in-game badge (`common` / `uncommon` / `rare` / `epic` / `legendary` / `unreal`).
- `slot_size` — cells the miner occupies (1 or 2).

---

## Running scripts individually

All scripts live in `app/` and are run from the `root/` directory.

### parse_room.py

```bash
python app/parse_room.py
python app/parse_room.py html_page/MyRoom.html   # specific file
```

### visualize_room.py

```bash
python app/visualize_room.py
```

### scrape_miners.py

```bash
python app/scrape_miners.py "Antminer S19"   # fetch / refresh one miner
python app/scrape_miners.py                  # full scrape (slow)
```

### optimizer.py

```bash
python app/optimizer.py
python app/optimizer.py --dry-run   # print plan without saving
```

### vis_swaps.py

```bash
python app/vis_swaps.py        # all rooms
python app/vis_swaps.py 2      # room 2 only
```

### select_locked.py

```bash
python app/select_locked.py
```

### select_sets.py

```bash
python app/select_sets.py
```

---

## Notes

- **Missing miner images** — renders as a gray placeholder. Retry with `python app/scrape_miners.py "Miner Name"`.
- **Scraper rate limiting** — waits 2 s between pages, retries up to 4 times with exponential back-off.
- **Multiple rooms** — one `.html` per room in `html_page/`. Processed in alphabetical order so the default browser save names (`… Game.html`, `… Game 2.html`, …) map to room 1, room 2, … correctly.

## Known limitations

- Rack bonuses are not taken into account.