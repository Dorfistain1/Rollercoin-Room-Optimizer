import json

from parse_room import HTML_DIR
from optimizer import (
    load_all_rooms, load_inventory, load_miners_data, load_set_groups,
    load_locked, LOCKED_JSON,
)
from merge_planner import run_merge_planning

rooms = load_all_rooms()
inv_list = load_inventory()
miners_db = load_miners_data()
set_groups = load_set_groups()
locked_set = load_locked()

if locked_set and set_groups:
    _raw_locked = json.loads(LOCKED_JSON.read_text(encoding="utf-8"))
    _set_member_keys = {
        (sg["room"] - 1, sg["rack"], n.lower())
        for sg in set_groups
        for n in sg.get("member_names", [])
    }
    locked_set = {
        (e["room"] - 1, e["rack"], e["miner_idx"])
        for e in _raw_locked
        if (e["room"] - 1, e["rack"], e["name"].lower()) not in _set_member_keys
    }

result = run_merge_planning(HTML_DIR, rooms, inv_list, miners_db, 0.48, set_groups, locked_set)

if result is not None:
    import vis_swaps
    vis_swaps.main()
    print("DONE")
else:
    print("ABORTED (no merge result)")
