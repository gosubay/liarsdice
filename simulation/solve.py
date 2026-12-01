#!/usr/bin/env python3
"""
Solve the KTV Liar's Dice auction with 1-step-recall CFR+ and 2D joint reach,
then marginalize and export the average policy in the exact format
`simulation/build-gto-policy.mjs` consumes.

    python simulation/solve.py --config simulation/solve-config.json
    node simulation/build-gto-policy.mjs simulation/solves/cfr-average-policy.json

or both at once:  npm run gto:rebuild

Every setting can live in the JSON config (see simulation/solve-config.json) or be
passed on the command line; the command line wins. Ctrl+C once finishes the current
iteration and saves what it has; Ctrl+C twice quits without saving.

UPGRADES IN THIS VERSION
------------------------
1. 1-STEP BID HISTORY: Solves over `(previous_bid, current_bid)` states so the
   solver distinguishes an opening bid from a raise or face-pivot, then weights
   and marginalizes back to `P0_<hand>_<current_bid>` on export so `app/gto-policy.json`
   and the Solver UI work with zero changes.
2. 2D JOINT REACH: Tracks the full `(actor_hand, bidder_hand)` joint reach matrix
   at every state rather than 1D marginals, preserving exact Bayesian range
   correlation between both players' cups.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import signal
import sys
import time
from collections import Counter

try:
    import numpy as np
except ImportError:  # pragma: no cover
    sys.exit("numpy is required:  pip install numpy")

FACE_ORDER = [2, 3, 4, 5, 6, 1]          # lowest to highest
TOTAL_DICE = 10
OPENING_FLOOR = {"wild": 3, "zhai": 2, "ones": 2}


def rank(face: int) -> int:
    return FACE_ORDER.index(face)


def opening_floor(face: int, zhai: bool) -> int:
    if face == 1:
        return OPENING_FLOOR["ones"]
    return OPENING_FLOOR["zhai"] if zhai else OPENING_FLOOR["wild"]


def is_legal(current, nxt, max_quantity: int) -> bool:
    """Mirrors bidIsLegal() in app/page.tsx."""
    q, f, z = nxt
    if q < 1 or q > max_quantity:
        return False
    if f == 1 and not z:
        return False                      # a bid on ones is always zhai
    if current is None:
        return q >= opening_floor(f, z)
    cq, cf, cz = current
    if cz and not z:                      # fei: breaking zhai
        return q >= cq * 2
    return q > cq or (q == cq and rank(f) > rank(cf))


# --------------------------------------------------------------------------- #
# Hands
# --------------------------------------------------------------------------- #

def all_hands():
    """The 252 sorted five-dice hands, each as a digit string, with its chance weight."""
    hands, weights = [], []
    for combo in itertools.combinations_with_replacement(range(1, 7), 5):
        counts = Counter(combo)
        perms = 120
        for n in counts.values():
            for i in range(2, n + 1):
                perms //= i
        hands.append("".join(str(d) for d in combo))
        weights.append(perms / 7776.0)
    return hands, np.array(weights, dtype=np.float64)


def apply_reroll(hands, weights, mode: str) -> np.ndarray:
    """Fold a one-off straight re-roll into the prior over hands."""
    if mode == "none":
        return weights
    w = weights.copy()
    moved = 0.0
    for i, hand in enumerate(hands):
        distinct = len(set(hand)) == 5
        if not distinct:
            continue
        if mode == "no-one" and "1" in hand:
            continue
        moved += w[i]
        w[i] = 0.0
    w += moved * weights
    return w


# --------------------------------------------------------------------------- #
# Bids and the 1-Step Recall State Graph
# --------------------------------------------------------------------------- #

def build_states(max_quantity: int):
    """Build both the base bid list and the 1-step recall `(prev_bid, curr_bid)`
    state graph in topological order."""
    every = []
    for q in range(1, max_quantity + 1):
        for f in range(1, 7):
            if f == 1:
                every.append((q, f, True))
            else:
                every.append((q, f, False))
                every.append((q, f, True))

    reachable_bids = {b for b in every if is_legal(None, b, max_quantity)}
    frontier = list(reachable_bids)
    while frontier:
        current = frontier.pop()
        for candidate in every:
            if candidate not in reachable_bids and is_legal(current, candidate, max_quantity):
                reachable_bids.add(candidate)
                frontier.append(candidate)

    base_bids = sorted(reachable_bids, key=lambda b: (b[0], rank(b[1]), b[2]))
    base_index = {b: i for i, b in enumerate(base_bids)}

    # Each state is (prev_bid_idx_or_None, curr_bid_idx)
    raw_states = []
    for b_idx, b in enumerate(base_bids):
        if is_legal(None, b, max_quantity):
            raw_states.append((None, b_idx))
        for p_idx, p in enumerate(base_bids):
            if is_legal(p, b, max_quantity):
                raw_states.append((p_idx, b_idx))

    # Sort topologically by current bid (since any legal raise strictly advances curr_bid)
    states = sorted(raw_states, key=lambda st: (st[1], -1 if st[0] is None else st[0]))
    state_index = {st: i for i, st in enumerate(states)}

    children = []
    for prev_idx, curr_idx in states:
        curr_bid = base_bids[curr_idx]
        kids = []
        for nxt_idx, nxt_bid in enumerate(base_bids):
            if is_legal(curr_bid, nxt_bid, max_quantity):
                kids.append(state_index[(curr_idx, nxt_idx)])
        children.append(kids)

    opening = [
        state_index[(None, b_idx)]
        for b_idx, b in enumerate(base_bids)
        if is_legal(None, b, max_quantity)
    ]

    for i, kids in enumerate(children):
        assert all(k > i for k in kids), "state order is not topological"

    return base_bids, states, children, opening


def support_matrix(hands, base_bids) -> np.ndarray:
    """sup[h][b] = how many dice hand h contributes towards base bid b."""
    sup = np.zeros((len(hands), len(base_bids)), dtype=np.int16)
    for h, hand in enumerate(hands):
        counts = Counter(hand)
        ones = counts["1"]
        for b, (_, face, zhai) in enumerate(base_bids):
            named = counts[str(face)]
            sup[h, b] = named if (zhai or face == 1) else named + ones
    return sup


def state_name(bid) -> str:
    q, f, z = bid
    return f"Q{q}_F{f}_{'ZHAI' if z else 'WILD'}"


def action_name(bid) -> str:
    q, f, z = bid
    return f"BID_Q{q}_F{f}_ZHAI" if z else f"BID_Q{q}_F{f}"


# --------------------------------------------------------------------------- #
# CFR+ with 2D Joint Reach
# --------------------------------------------------------------------------- #

def normalise_rows(rows: np.ndarray) -> np.ndarray:
    total = rows.sum(axis=1, keepdims=True)
    n = rows.shape[1]
    return np.where(total > 0, rows / np.maximum(total, 1e-300), 1.0 / n)


def regret_match(regret: np.ndarray) -> np.ndarray:
    positive = np.maximum(regret, 0.0)
    total = positive.sum(axis=1, keepdims=True)
    n = regret.shape[1]
    return np.where(total > 0, positive / np.maximum(total, 1e-300), 1.0 / n)


def solve(iters: int, max_quantity: int, reroll: str, report_every: int,
          checkpoints=(), on_checkpoint=None, should_stop=lambda: False):
    hands, raw_weights = all_hands()
    weights = apply_reroll(hands, raw_weights, reroll)
    weights = weights / weights.sum()
    n_hands = len(hands)
    prior_joint = np.outer(weights, weights)   # [h0, h1]

    base_bids, states, children, opening = build_states(max_quantity)
    n_states = len(states)
    sup = support_matrix(hands, base_bids)

    print(f"{n_hands} hands - {len(base_bids)} base bids - {n_states} 1-step states + 1 opening - "
          f"{sum(len(c) for c in children) + len(opening)} edges", flush=True)

    # Challenge payoff per base bid: call_u_base[b][i][j] = +1 if actor (i) beats bidder (j)
    call_u_base = []
    for b, (q, _, _) in enumerate(base_bids):
        total = sup[:, b][:, None] + sup[:, b][None, :]
        call_u_base.append(np.where(total < q, 1.0, -1.0))

    # Actions: index 0 is CALL at a bid state; the opening state cannot call.
    regret = [np.zeros((n_hands, 1 + len(children[s]))) for s in range(n_states)]
    average = [np.zeros((n_hands, 1 + len(children[s]))) for s in range(n_states)]
    open_regret = np.zeros((n_hands, len(opening)))
    open_average = np.zeros((n_hands, len(opening)))

    # value[s][i][j]: expected payoff for actor (holding i) against bidder (holding j)
    value = [np.zeros((n_hands, n_hands)) for _ in range(n_states)]
    value_t = [np.zeros((n_hands, n_hands)) for _ in range(n_states)]

    started = time.time()
    previous = None
    completed = 0
    checkpoints = set(checkpoints)

    for t in range(1, iters + 1):
        sigma = [regret_match(r) for r in regret]
        open_sigma = regret_match(open_regret)

        # ---- forward: exact 2D joint reach [actor_hand, bidder_hand] ----------
        joint = [np.zeros((n_hands, n_hands)) for _ in range(n_states)]
        for k, s in enumerate(opening):
            # Opener (h0) opens; responder (h1) becomes actor at state s
            # joint[s][h1, h0] = w[h1] * w[h0] * open_sigma[h0, k]
            joint[s] += (prior_joint * open_sigma[:, k][:, None]).T

        for s in range(n_states):
            js = joint[s]
            if js.max() == 0.0:
                continue
            for k, child in enumerate(children[s]):
                # Actor at s (h_act) bids action k+1, becoming bidder at child;
                # Bidder at s (h_bid) becomes actor at child.
                # joint[child][h_bid, h_act] += js[h_act, h_bid] * sigma[s][h_act, k+1]
                joint[child] += (js * sigma[s][:, k + 1][:, None]).T

        # ---- backward: values, then CFR+ regrets at the same state ------------
        for s in range(n_states - 1, -1, -1):
            b_idx = states[s][1]
            cu = call_u_base[b_idx]
            acc = sigma[s][:, 0:1] * cu
            for k, child in enumerate(children[s]):
                acc -= sigma[s][:, k + 1:k + 2] * value_t[child]
            value[s] = acc
            value_t[s] = np.ascontiguousarray(acc.T)

            js = joint[s]
            if js.max() > 0.0:
                # Row-wise expected value against the conditional opponent distribution
                # baseline[i] = sum_j js[i, j] * acc[i, j]
                baseline = np.einsum("ij,ij->i", js, acc)
                inst = np.empty_like(regret[s])
                inst[:, 0] = np.einsum("ij,ij->i", js, cu) - baseline
                for k, child in enumerate(children[s]):
                    inst[:, k + 1] = -np.einsum("ij,ij->i", js, value_t[child]) - baseline
                regret[s] = np.maximum(regret[s] + inst, 0.0)      # CFR+

                # Weight average strategy by actor reach probability at state s
                actor_reach = js.sum(axis=1)
                average[s] += t * actor_reach[:, None] * sigma[s]

        # ---- the opening decision --------------------------------------------
        open_vals = np.empty((n_hands, len(opening)))
        for k, child in enumerate(opening):
            open_vals[:, k] = -(value_t[child] @ weights)
        open_base = (open_vals * open_sigma).sum(axis=1)
        open_regret = np.maximum(open_regret + open_vals - open_base[:, None], 0.0)
        open_average += t * weights[:, None] * open_sigma

        if report_every and (t % report_every == 0 or t == iters):
            snapshot = np.concatenate(
                [normalise_rows(a).ravel() for a in [open_average] + average])
            drift = float(np.abs(snapshot - previous).mean()) if previous is not None else float("nan")
            previous = snapshot
            ev = float(open_base @ weights)
            print(f"  iter {t:>5}/{iters}  opener EV {ev:+.4f}  "
                  f"policy drift {drift:.2e}  {time.time() - started:6.1f}s", flush=True)

        completed = t
        if on_checkpoint and t in checkpoints and t != iters:
            on_checkpoint(t, hands, base_bids, states, children, opening, average, open_average)
        if should_stop():
            print(f"  stopped early after iteration {t}", flush=True)
            break

    return hands, weights, base_bids, states, children, opening, average, open_average, completed


# --------------------------------------------------------------------------- #
# Export (marginalizes 1-step recall states back to current bid for the UI)
# --------------------------------------------------------------------------- #

def export(path, hands, base_bids, states, children, opening, average, open_average):
    """Marginalize `(prev_bid, curr_bid)` average strategies back to `P0_<hand>_<curr_bid>`
    weighted by reach mass (`average[s]` already stores reach-weighted action sums),
    so `build-gto-policy.mjs` and the Solver tab work unchanged."""
    out = {}
    floor = 1e-4
    n_hands = len(hands)

    def row(key, weights_row, names):
        total = weights_row.sum()
        if total <= 0:
            out[key] = {name: 1.0 / len(names) for name in names}
            return
        share = weights_row / total
        kept = share >= floor
        if not kept.any():
            kept = share == share.max()
        share = share * kept
        share = share / share.sum()
        out[key] = {name: round(float(p), 6) for name, p, k in zip(names, share, kept) if k}

    open_names = [action_name(base_bids[states[c][1]]) for c in opening]
    for h, hand in enumerate(hands):
        row(f"P0_{hand}_Q0_F0_WILD", open_average[h], open_names)

    # Accumulate reach-weighted action counts across all 1-step states sharing base bid b
    for b_idx, bid in enumerate(base_bids):
        names = ["CALL"] + [
            action_name(nxt_bid)
            for nxt_bid in base_bids
            if is_legal(bid, nxt_bid, TOTAL_DICE)
        ]
        name_to_col = {name: i for i, name in enumerate(names)}
        merged = np.zeros((n_hands, len(names)), dtype=np.float64)

        for s, (_, curr_b) in enumerate(states):
            if curr_b != b_idx:
                continue
            merged[:, 0] += average[s][:, 0]
            for k, child in enumerate(children[s]):
                child_bid = base_bids[states[child][1]]
                col = name_to_col[action_name(child_bid)]
                merged[:, col] += average[s][:, k + 1]

        st_name = state_name(bid)
        for h, hand in enumerate(hands):
            row(f"P0_{hand}_{st_name}", merged[h], names)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(out, handle, separators=(",", ":"))
    return out


def self_check(out, hands, base_bids, max_quantity):
    """Fail loudly rather than shipping a policy with holes or illegal moves."""
    expected_states = {"Q0_F0_WILD"} | {state_name(b) for b in base_bids}
    seen_states = {k.split("_", 2)[2] for k in out}
    assert seen_states == expected_states, "state list does not match the rules"
    assert len(out) == len(hands) * len(expected_states), "missing hand/state rows"
    assert not any(s.endswith("_F1_WILD") for s in seen_states), "wild ones is not a legal bid"
    for key, mix in out.items():
        assert abs(sum(mix.values()) - 1.0) < 1e-4, f"{key} does not sum to 1"
    print(f"self-check passed: {len(expected_states)} states x {len(hands)} hands "
          f"= {len(out)} rows, quantity capped at {max_quantity}")


DEFAULTS = {
    "iters": 3000,
    "max_quantity": TOTAL_DICE,
    "reroll": "none",
    "out": "simulation/solves/cfr-average-policy.json",
    "report_every": 250,
    "checkpoints": [],
    "checkpoint_dir": "simulation/solves/checkpoints",
}


def load_config(path):
    """Read a JSON settings file. Keys starting with an underscore are notes and are
    ignored; anything else must be a known setting, so a typo fails loudly."""
    with open(path, encoding="utf-8-sig") as handle:
        raw = json.load(handle)
    config = {k: v for k, v in raw.items() if not k.startswith("_")}
    unknown = set(config) - set(DEFAULTS)
    if unknown:
        sys.exit(f"{path}: unknown setting(s) {sorted(unknown)}; "
                 f"known settings are {sorted(DEFAULTS)}")
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", help="JSON settings file, e.g. simulation/solve-config.json")
    parser.add_argument("--iters", type=int,
                        help="CFR+ iterations (default 3000)")
    parser.add_argument("--max-quantity", type=int,
                        help=f"highest quantity in the action set (default {TOTAL_DICE})")
    parser.add_argument("--reroll", choices=["none", "no-one", "all"],
                        help="fold a straight re-roll into the hand prior (default none)")
    parser.add_argument("--out", help="where the final policy is written")
    parser.add_argument("--report-every", type=int, help="print progress every N iterations")
    parser.add_argument("--checkpoints", type=lambda v: [int(x) for x in v.split(",") if x],
                        help="comma-separated iterations to also save, e.g. 1000,5000,20000")
    parser.add_argument("--checkpoint-dir", help="where checkpoint policies are written")
    cli = parser.parse_args()

    settings = dict(DEFAULTS)
    if cli.config:
        settings.update(load_config(cli.config))
    for key in DEFAULTS:
        value = getattr(cli, key)
        if value is not None:
            settings[key] = value
    if settings["reroll"] not in ("none", "no-one", "all"):
        sys.exit(f"reroll must be none, no-one or all, not {settings['reroll']!r}")
    print("settings: " + ", ".join(f"{k}={settings[k]}" for k in DEFAULTS), flush=True)

    if settings["reroll"] != "none":
        print("NOTE: --reroll changes the hand prior, but build-gto-policy.mjs still\n"
              "      computes the shipped `w` weights from the raw multinomial. Update\n"
              "      weightOf() there to match before shipping such a solve.\n")

    stop = {"requested": False}

    def request_stop(_signum, _frame):
        if stop["requested"]:
            raise KeyboardInterrupt
        stop["requested"] = True
        print("\nCtrl+C: finishing this iteration, then saving. "
              "Press Ctrl+C again to quit without saving.", flush=True)

    signal.signal(signal.SIGINT, request_stop)
    if hasattr(signal, "SIGBREAK"):                  # Ctrl+Break on Windows
        signal.signal(signal.SIGBREAK, request_stop)

    def save_checkpoint(t, hands, base_bids, states, children, opening, average, open_average):
        base = os.path.splitext(os.path.basename(settings["out"]))[0]
        path = os.path.join(settings["checkpoint_dir"], f"{base}-iter{t}.json")
        export(path, hands, base_bids, states, children, opening, average, open_average)
        print(f"  checkpoint saved: {path}", flush=True)

    result = solve(settings["iters"], settings["max_quantity"], settings["reroll"],
                   settings["report_every"], settings["checkpoints"], save_checkpoint,
                   lambda: stop["requested"])
    hands, _weights, base_bids, states, children, opening, average, open_average, completed = result
    if completed == 0:
        sys.exit("stopped before the first iteration finished; nothing written")
    out = export(settings["out"], hands, base_bids, states, children, opening, average, open_average)
    self_check(out, hands, base_bids, settings["max_quantity"])
    size = os.path.getsize(settings["out"]) / 1024 / 1024
    print(f"wrote {settings['out']}  ({size:.2f} MB, {completed} iterations)")
    print(f"next:  node simulation/build-gto-policy.mjs {settings['out']}")


if __name__ == "__main__":
    main()
