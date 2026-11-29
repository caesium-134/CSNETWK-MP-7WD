# End-to-end: lobby -> HELLO -> ceremony -> 3 Ages -> scoring, k peers in threads over real UDP on this machine.
# To Run: python test_session.py [k]
# Uses synthetic cards (does not need Card_Database_7WD.xlsx) 
import sys
import threading

from cards import Card, WonderBoard, WonderStage, parse_cost
from net.peer_host import Peer_Host
from net.lobby.lobby import Lobby
from session import Session

BOARDS = [("Alexandria", "Glass"), ("Babylon", "Clay"), ("Ephesos", "Papyrus"), ("Gizah", "Stone"),
          ("Halikarnassos", "Textile"), ("Olympia", "Wood"), ("Rhodos", "Ore")]
KINDS = [("Brown", "Produces 1 Wood", "Free"), ("Brown", "Produces 1 Ore", "Free"), ("Brown", "Produces 1 Clay", "1 coin"),
         ("Grey", "Produces 1 Glass", "Free"), ("Blue", "3 Victory Points (fixed)", "1 Stone"),
         ("Red", "1 Military Shields", "1 Ore"), ("Green", "Science symbol: Tablet", "1 Glass"),
         ("Yellow", "Gain 1 coins immediately", "Free")]


def world():
    wonders = {}
    for name, res in BOARDS:
        for side in "AB":
            wonders[(name, side)] = WonderBoard(name, side, res, [
                WonderStage(1, parse_cost("2 Wood"), "3 Victory Points (fixed)"),
                WonderStage(2, parse_cost("2 Clay"), "2 Military Shields"),
                WonderStage(3, parse_cost("3 Stone"), "7 Victory Points (fixed)")])
    db = {}
    for age in (1, 2, 3):
        for i, (color, effect, cost) in enumerate(KINDS):
            counts = {}
            for k in range(3, 8):
                total = 7 * k - (k + 2 if age == 3 else 0)
                counts[k] = total // len(KINDS) + (i < total % len(KINDS))
            name = f"A{age} {color} {i}"
            db[name] = Card(name, color, age, parse_cost(cost), effect, None, None, {age: counts})
    for g in range(10):
        db[f"Guild {g}"] = Card(f"Guild {g}", "Purple", 3, parse_cost("Free"),
                                "Gain 1 Victory Points for each Brown card on your own board, left neighbor and right neighbor",
                                None, None, {})
    return db, wonders


def play(k):
    db, wonders = world()
    results, errors = [None] * k, []

    def one(i):
        try:
            host = Peer_Host(f"peer{i}")
            sid, host, manifest = Lobby(f"peer{i}", host, announce_interval=0.2, stale=1.5, quiet=1.0,
                                        timeout=30, linger=3).start("e2e-room")
            assert sid, "lobby failed"
            me = [p for p in manifest]  # find own entry through the Lobby object is not exposed here
            results[i] = (host, sid, manifest)
        except Exception as e:
            errors.append(e)
    # lobby needs the Lobby object to know our lobby_peer_id, so keep them
    lobbies, hosts = [], []
    for i in range(k):
        h = Peer_Host(f"peer{i}"); hosts.append(h)
        lobbies.append(Lobby(f"peer{i}", h, announce_interval=0.2, stale=1.5, quiet=1.0, timeout=30, linger=3))
    finals = [None] * k

    def game(i):
        try:
            sid, host, manifest = lobbies[i].start("e2e-room")
            assert sid, "lobby failed"
            finals[i] = Session(f"peer{i}", host, sid, manifest, lobbies[i].lobby_peer_id, db, wonders).run()
        except Exception as e:
            import traceback; traceback.print_exc(); errors.append(e)
    ts = [threading.Thread(target=game, args=(i,), daemon=True) for i in range(k)]
    [t.start() for t in ts]; [t.join(240) for t in ts]
    assert not errors, errors
    assert all(f for f in finals), "some peer did not finish"
    tabs = [[(r["seat"], r["total"]) for r in f] for f in finals]
    print("RESULTS agree on totals:", all(sorted(t) == sorted(tabs[0]) for t in tabs))
    return finals


if __name__ == "__main__":
    play(int(sys.argv[1]) if len(sys.argv) > 1 else 3)