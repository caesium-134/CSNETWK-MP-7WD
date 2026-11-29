"""Wonder abilities: legal use is accepted, cheating is flagged. Run: python3 test_abilities.py"""
import random
from cards import load_cards, load_wonders
from stats import best_copied_guild, tableau_stats
from turn import DraftPeer

db, w = load_cards(), load_wonders()
boards = [w[("Olympia", "A")], w[("Halikarnassus", "A")], w[("Babylon", "B")], w[("Gizah", "A")]]
rx = DraftPeer(3, 4, boards, db, rng=random.Random(1))       # a bystander that checks everyone
ZERO = {"coins": 0, "resources_bought": []}


def build(seat, age, turn, card, bonus=None):
    p = {"action": "BUILD", "age": age, "turn": turn, "card_id": card, "cost_paid": ZERO}
    return rx.on_action_announce(seat, p)


# ---- Olympia A stage 2: one free build per Age ----
rx.tab[0].stages = 2
assert build(0, 1, 1, "Aqueduct") is None                     # expensive card, zero cost: uses the ability
assert 1 in rx.tab[0].free_used
assert build(0, 1, 2, "Library") == "PROTOCOL_VIOLATION"      # second free build in the same Age
assert build(0, 2, 1, "Arena") is None                         # new Age, ability is back
print("Olympia A: once per Age OK")

# no ability -> a free expensive build is flagged
assert build(3, 1, 3, "Aqueduct") == "PROTOCOL_VIOLATION"
print("free build without the ability flagged: OK")

# ---- Halikarnassus: bonus build right after completing the stage, this turn only ----
rx.tab[1].stages = 1
stage = {"action": "WONDER_STAGE", "age": 1, "turn": 4, "stage_index": 2}
assert rx.on_action_announce(1, stage) is None
assert build(1, 1, 4, "Stone Pit") is None                     # the bonus build
assert build(1, 1, 4, "Clay Pit") == "PROTOCOL_VIOLATION"      # right was used up
assert rx.on_action_announce(1, {"action": "DISCARD", "age": 1, "turn": 5}) is None
assert build(1, 1, 5, "Loom") == "PROTOCOL_VIOLATION"           # no bonus on other turns
print("Halikarnassus: bonus build this turn only OK")

# ---- Babylon B stage 2: last card, turn 6 only ----
rx.tab[2].stages = 2
assert rx.on_action_announce(2, {"action": "DISCARD", "age": 1, "turn": 6}) is None
assert build(2, 1, 6, "Theater") is None                       # bonus on turn 6
assert rx.on_action_announce(2, {"action": "DISCARD", "age": 2, "turn": 5}) is None
assert build(2, 2, 5, "Temple") == "PROTOCOL_VIOLATION"         # not turn 6
print("Babylon B: last card on turn 6 only OK")

# ---- Olympia B stage 3: best neighbor guild, same pick everywhere ----
from economy import Tableau
me = Tableau(0, w[("Olympia", "B")], db); me.stages = 3
L = Tableau(1, w[("Gizah", "A")], db); R = Tableau(2, w[("Gizah", "A")], db)
L.built = ["Workers Guild", "Lumber Yard", "Stone Pit"]
R.built = ["Magistrates Guild", "Clay Pit", "Loom"]
me.built = ["Altar", "Loom"]
pick = best_copied_guild(me, L, R, db)
assert pick in ("Workers Guild", "Magistrates Guild") and pick == best_copied_guild(me, L, R, db)
assert tableau_stats(me, L, R, db, copied_guild=pick)["guilds"] > 0
me.stages = 2
assert best_copied_guild(me, L, R, db) is None                 # stage 3 not built yet
print("Olympia B: copy best neighbor guild OK ->", pick)
