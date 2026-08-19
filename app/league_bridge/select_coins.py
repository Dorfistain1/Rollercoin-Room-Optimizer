"""
select_coins.py — Pick which coins to bridge-search on.

Usage:
    python app/league_bridge/select_coins.py

Output:
    data/coin_selection.json — list of coin tickers to check in search.py
"""

import json
import sys
import tkinter as tk
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, str(Path(__file__).parent))
from rc_calculator_client import COINS, GAME_TOKENS, ALL_TICKERS

SELECTION_JSON = Path(__file__).parent.parent.parent / "data/coin_selection.json"


def _load_existing() -> set[str]:
    if SELECTION_JSON.exists():
        try:
            return set(json.loads(SELECTION_JSON.read_text(encoding="utf-8")))
        except Exception:
            pass
    return set()


def main() -> None:
    existing = _load_existing()

    root = tk.Tk()
    root.title("RollerCoin — Pick coins to bridge-search")

    tk.Label(
        root,
        text="Which coins do you care about?\nsearch.py finds the league-bridge power for each checked coin.",
        font=("Arial", 10),
        justify=tk.LEFT,
        padx=12, pady=8,
    ).pack(anchor=tk.W)

    vars_: dict[str, tk.BooleanVar] = {}
    cols = 3

    tk.Label(root, text="Cryptocurrencies", font=("Arial", 9, "bold"), fg="#666").pack(
        anchor=tk.W, padx=12, pady=(4, 0)
    )
    crypto_grid = tk.Frame(root, padx=12)
    crypto_grid.pack(fill=tk.BOTH, expand=True)
    for i, coin in enumerate(COINS):
        var = tk.BooleanVar(value=(coin in existing) or not existing)
        vars_[coin] = var
        tk.Checkbutton(crypto_grid, text=coin, variable=var, font=("Arial", 11)).grid(
            row=i // cols, column=i % cols, sticky=tk.W, padx=8, pady=4
        )

    tk.Label(root, text="Game tokens", font=("Arial", 9, "bold"), fg="#666").pack(
        anchor=tk.W, padx=12, pady=(8, 0)
    )
    token_grid = tk.Frame(root, padx=12)
    token_grid.pack(fill=tk.BOTH, expand=True)
    for i, coin in enumerate(GAME_TOKENS):
        var = tk.BooleanVar(value=(coin in existing) or not existing)
        vars_[coin] = var
        tk.Checkbutton(token_grid, text=coin, variable=var, font=("Arial", 11)).grid(
            row=i // cols, column=i % cols, sticky=tk.W, padx=8, pady=4
        )

    def save_and_close() -> None:
        selected = [c for c in ALL_TICKERS if vars_[c].get()]
        SELECTION_JSON.write_text(
            json.dumps(selected, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(f"Saved {len(selected)} coin(s) to {SELECTION_JSON}: {', '.join(selected)}")
        root.destroy()

    tk.Button(
        root, text="Done — save & close", bg="#27ae60", fg="white",
        font=("Arial", 10, "bold"), padx=10, pady=6, command=save_and_close,
    ).pack(pady=10)

    root.protocol("WM_DELETE_WINDOW", save_and_close)
    root.mainloop()


if __name__ == "__main__":
    main()
