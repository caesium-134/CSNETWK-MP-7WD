# Tests for the randomness ceremony (RFC 7.6)  
# To Run: python test_seed.py (make sure you're in the src folder, then PYTHONPATH=draft;.)
# Uses synthetic card/board data, does not need Card_Database_7WD.xlsx  
import collections
import itertools

from cards import Card, WonderBoard, WonderStage, parse_cost
from seed import (SeedCeremony, HashPRNG, derive_seed, derive_ring, derive_boards, derive_guilds,
                  sha256, SEED_COMMIT, SEED_REVEAL, RING_CONFIRM, ERROR)

BOARDS = ["Alexandria", "Babylon", "Ephesos", "Gizah", "Halikarnassos", "Olympia", "Rhodos"]
GUILDS = [f"Guild {i}" for i in range(10)]


def make_world():
    wonders = {(n, s): WonderBoard(n, s, "Wood", [WonderStage(1, parse_cost("Free"), "")]) for n in BOARDS for s in "AB"}
    db = {}
    for age in (1, 2, 3):
        # four filler cards per age, counts add up to 7k
        for j in range(4):                         
            counts = {k: (7 * k - (k + 2 if age == 3 else 0)) // 4 + (j < (7 * k - (k + 2 if age == 3 else 0)) % 4)
                      for k in range(3, 8)}
            db[f"Age{age}-card{j}"] = Card(f"Age{age}-card{j}", "Brown", age, parse_cost("Free"), "", None, None,
                                           {age: counts})
    for g in GUILDS:
        db[g] = Card(g, "Purple", 3, parse_cost("Free"), "", None, None, {})
    return wonders, db


class Bus:
    """In-memory network: broadcasts are queued, pump() delivers them, `blocked` drops traffic."""
    def __init__(self):
        self.nodes, self.queue, self.blocked, self.errors = {}, collections.deque(), set(), []

    def net(self, pid):
        bus = self

        class N:
            def broadcast(self, typ, payload):
                bus.queue.append((pid, typ, payload))
        return N()

    def pump(self):
        while self.queue:
            src, typ, payload = self.queue.popleft()
            if typ == ERROR:
                self.errors.append((src, payload["code"], payload["offending_peer"]))
            for dst, c in self.nodes.items():
                if dst == src or src in self.blocked:
                    continue
                handler = {SEED_COMMIT: c.handle_seed_commit, SEED_REVEAL: c.handle_seed_reveal,
                           RING_CONFIRM: c.handle_ring_confirm}.get(typ)
                if handler:
                    handler(src, payload)


def build(k, **kw):
    wonders, db = make_world()
    bus, now, drops = Bus(), [0.0], []
    ids = list(range(1, k + 1))
    for p in ids:
        bus.nodes[p] = SeedCeremony(bus.net(p), p, ids, wonders, db, clock=lambda: now[0],
                                    on_drop=lambda q, r, me=p: drops.append((me, q, r)), **kw)
    return bus, now, drops, wonders, db


# 1.) every peer derives the same everything, k = 3..7 
for k in range(3, 8):
    for use_sides in (False, True):
        bus, now, drops, wonders, db = build(k, use_sides=use_sides)
        for c in bus.nodes.values():
            c.start()
        bus.pump()
        res = [c.result for c in bus.nodes.values()]
        assert all(c.phase == "DONE" for c in bus.nodes.values()) and not drops and not bus.errors
        assert all(r.seed == res[0].seed and r.ring == res[0].ring and r.boards == res[0].boards
                   and r.guilds == res[0].guilds for r in res)
        assert sorted(res[0].ring) == list(range(1, k + 1))
        # one seat each
        assert sorted(r.my_seat for r in res) == list(range(k))           
        assert len({b[0] for b in res[0].boards}) == k and len(res[0].guilds) == k + 2
        
        if not use_sides:
            assert all(s == "A" for _, s in res[0].boards)
        
        # identical shuffled decks
        decks = [r.decks(db) for r in res]                                  
        
        assert all(d == decks[0] for d in decks)
        assert all(len(decks[0][a]) == 7 * k for a in (1, 2, 3))
        assert set(res[0].guilds) <= set(decks[0][3])
        assert len(res[0].board_objects(wonders)) == k

print("1) all peers agree on seed, ring, boards, guilds, decks (k=3..7, sides on/off): OK")

# 2.) different nonces -> different outcome; derivations are deterministic 
seed = sha256(b"x")
assert derive_ring(seed, [1, 2, 3, 4]) == derive_ring(seed, [4, 3, 2, 1])
assert derive_boards(seed, BOARDS, 4) == derive_boards(seed, reversed(BOARDS), 4)
assert derive_guilds(seed, GUILDS, 5) == derive_guilds(seed, reversed(GUILDS), 5)
assert derive_seed({2: b"b" * 32, 1: b"a" * 32}) == sha256(b"a" * 32 + b"b" * 32)

rings = {tuple(derive_ring(sha256(bytes([i])), range(1, 6))) for i in range(60)}
# seed moves the seating
assert len(rings) > 20                                                      

sides = collections.Counter(s for i in range(200) for _, s in derive_boards(sha256(bytes([i, 1])), BOARDS, 7, True))
# side bit is roughly fair
assert 500 < sides["B"] < 900, sides                                        
print("2) derivations are order-independent and seed-dependent: OK")

# 3.) PRNG: reproducible, a true permutation, roughly uniform 
a, b = list(range(52)), list(range(52))
HashPRNG(seed, "age1").shuffle(a); HashPRNG(seed, "age1").shuffle(b)
assert a == b and sorted(a) == list(range(52)) and a != list(range(52))
c = list(range(52)); HashPRNG(seed, "age2").shuffle(c)
assert c != a
pos = collections.Counter(); r = HashPRNG(seed, "uniform")
for _ in range(6000):
    pos[r.randbelow(6)] += 1
assert all(800 < v < 1200 for v in pos.values()), pos
print("3) HashPRNG deterministic, permutation, unbiased: OK")

# 4.) lying SEED_REVEAL -> COMMITMENT_MISMATCH, dropped by everyone, game continues 
bus, now, drops, *_ = build(4)
liar_nonce = b"\x01" * 32

# peer 3 commits to nonce A ...
bus.nodes[3]._nonce = liar_nonce                       
real = bus.nodes[3].network.broadcast
bus.nodes[3].network.broadcast = lambda t, p: None if t == SEED_REVEAL else real(t, p)   # its honest reveal never leaves

for c in bus.nodes.values():
    c.start()

bus.pump()
bus.queue.append((3, SEED_REVEAL, {"nonce": "ff" * 32}))                                  
bus.pump()
assert {e[1:] for e in bus.errors if e[0] != 3} == {("COMMITMENT_MISMATCH", 3)}, bus.errors    
assert all(3 not in bus.nodes[p].live for p in (1, 2, 4))
assert {(me, q, r) for me, q, r in drops if me != 3} == {(p, 3, "PROTOCOL_VIOLATION") for p in (1, 2, 4)}

# survivors finish with 3 players
for p in (1, 2, 4):                                    
    assert bus.nodes[p].phase == "DONE" and bus.nodes[p].result.k == 3, (p, bus.nodes[p].phase)
assert bus.nodes[1].result.seed == bus.nodes[2].result.seed == bus.nodes[4].result.seed
print("4) wrong reveal -> COMMITMENT_MISMATCH broadcast, peer dropped, others continue with k=3: OK")

# 5.) silent peer: dropped after T_SEED_TIMEOUT at each of the barriers 
for silent_from in ("commit", "reveal", "confirm"):
    bus, now, drops, *_ = build(5)
    for p in (1, 2, 3, 4, 5):
        if silent_from == "commit" and p == 5:
            continue
        bus.nodes[p].start()
    
    # 5's later messages are lost
    if silent_from == "reveal":
        bus.blocked.add(5)                                                 
        bus.queue = collections.deque(m for m in bus.queue if not (m[0] == 5 and m[1] != SEED_COMMIT))
    if silent_from == "confirm":
        pass
    # let 5 behave until its own turn to be silent
    if silent_from == "confirm":
        # 5 reveals but never confirms
        class Mute:                                                         
            pass
        orig_broadcast = bus.nodes[5].network.broadcast
        bus.nodes[5].network.broadcast = lambda t, p, ob=orig_broadcast: None if t == RING_CONFIRM else ob(t, p)
    bus.pump()
    assert all(bus.nodes[p].phase != "DONE" for p in (1, 2, 3, 4))
    now[0] = 9.9; [bus.nodes[p].tick() for p in (1, 2, 3, 4)]
    assert all(bus.nodes[p].phase != "DONE" for p in (1, 2, 3, 4)), "must still wait before T_SEED_TIMEOUT"
    now[0] = 10.1
    for p in (1, 2, 3, 4):
        bus.nodes[p].tick()
    bus.pump()
    for p in (1, 2, 3, 4):
        assert bus.nodes[p].phase == "DONE" and 5 not in bus.nodes[p].live, (silent_from, p, bus.nodes[p].phase)
    assert {(me, q, r) for me, q, r in drops if me != 5} == {(p, 5, "TIMEOUT") for p in (1, 2, 3, 4)}
print("5) peer silent at commit / reveal / confirm barrier -> dropped after 10 s, others finish: OK")

# 6.) quorum loss aborts 
bus, now, drops, *_ = build(3)
aborted = []
bus.nodes[1].on_abort = lambda: aborted.append(1)
bus.nodes[1].start(); bus.pump()
now[0] = 10.1
bus.nodes[1].tick()
assert bus.nodes[1].phase == "ABORTED" and aborted == [1]
print("6) fewer than min_players left -> abort callback: OK")

# 7.) bad RING_CONFIRM -> RING_MISMATCH 
bus, now, drops, *_ = build(3)
for c in bus.nodes.values():
    c.start()
bus.pump()
seat1 = bus.nodes[1].result.seat_of[2]
bus.nodes[1].confirms.pop(2, None)
bus.nodes[1].phase = "CONFIRM"
bus.nodes[1].handle_ring_confirm(2, {"seat": (seat1 + 1) % 3, "wonder_board": "Gizah", "wonder_side": "A"})
assert ("RING_MISMATCH", 2) in [(c, p) for c, p, _ in bus.nodes[1].log] and 2 not in bus.nodes[1].live
print("7) inconsistent RING_CONFIRM -> RING_MISMATCH and drop: OK")

# 8.) malformed / out-of-phase input never crashes 
bus, now, drops, *_ = build(3)
c = bus.nodes[1]; c.start()
c.handle_seed_commit(2, "garbage"); c.handle_seed_commit(2, {"commitment": "XYZ"})
c.handle_seed_reveal(3, {"nonce": "00" * 32})
c.handle_ring_confirm(2, None); c.handle_seed_commit(99, {"commitment": "0" * 64})
assert [x[0] for x in c.log] == ["MALFORMED_MESSAGE", "MALFORMED_MESSAGE", "OUT_OF_PHASE", "MALFORMED_MESSAGE"], c.log
assert c.live == {1, 2, 3}
print("8) malformed / out-of-phase messages -> ERROR only, no crash: OK")