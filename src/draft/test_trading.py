# Tests for resource trading (RFC 7.9). Run: python3 test_trading.py
# Synthetic cards/boards, in-memory network, real DraftPeer from turn.py  
import collections
import random

from cards import Card, WonderBoard, WonderStage, parse_cost
from simulate import Recorder
from trading import TradeManager, RESOURCE_QUERY, RESOURCE_OFFER, RESOURCE_BUY, T_RESOURCE_TIMEOUT
from turn import DraftPeer


def card(name, cost, color="Grey", effect=""):
    return Card(name, color, 1, parse_cost(cost), effect, None, None, {})


DB = {c.name: c for c in [card("Forge", "1 Ore, 1 Clay"), card("Foundry", "1 Ore"),
                          card("West Trading Post", "Free", "Yellow"), card("Marketplace", "Free", "Yellow"),
                          card("Lumber Yard", "Free", "Brown", "Produces 1 Wood")]}

def board(name, start):
    return WonderBoard(name, "A", start, [WonderStage(1, parse_cost("Free"), "3 Victory Points (fixed)")])


class Net:
    """Directed in-memory network. drop(dst, typ) makes a seat deaf to one message type."""
    def __init__(self):
        self.q, self.sent, self.tm, self.deaf = collections.deque(), [], {}, set()

    def for_seat(self, seat):
        net = self

        class N:
            def send(self, dst, typ, payload):
                net.sent.append((seat, dst, typ, payload))
                net.q.append((seat, dst, typ, payload))
        return N()

    def pump(self):
        while self.q:
            src, dst, typ, p = self.q.popleft()
            if (dst, typ) in self.deaf:
                continue
            m = self.tm[dst]
            {RESOURCE_QUERY: m.handle_query, RESOURCE_OFFER: m.handle_offer, RESOURCE_BUY: m.handle_buy}[typ](src, p)


def world(buyer_built=(), buyer_coins=10, hand=("Forge", "Foundry", "Marketplace")):
    """3 peers. Seat 0 = buyer; its RIGHT neighbor (seat 1) starts with ORE, its LEFT neighbor (seat 2) with CLAY."""
    boards = [board("B0", "Wood"), board("B1", "Ore"), board("B2", "Clay")]
    net, now = Net(), [0.0]
    recs = [Recorder() for _ in range(3)]
    peers = []
    for s in range(3):
        peers.append(DraftPeer(s, 3, boards, DB, rng=random.Random(s), hooks=recs[s], clock=lambda: now[0],
                               chooser=lambda p, opts: ("Forge", "BUILD") if p.seat == 0 else (p.hand[0], "DISCARD")))
        peers[s].hand = list(hand)
    for p in peers:
        p.tab[0].built = list(buyer_built)
    peers[0].me.coins = buyer_coins
    for p in peers:
        p.begin_turn(1, 1)
        net.tm[p.seat] = TradeManager(net.for_seat(p.seat), p, clock=lambda: now[0])
    assert (peers[0].left, peers[0].right) == (2, 1)
    return peers, net, net.tm, now, recs


def run_buyer(peers, net, tm, now):
    buys = peers[0].prepare_resolve()
    tm[0].start(buys)
    net.pump()
    return buys, tm[0].poll()


# ---- 1. happy path: two neighbors, 2 coins per unit ----
peers, net, tm, now, recs = world()
buys, res = run_buyer(peers, net, tm, now)
assert sorted((s, b["resource"], b["qty"], b["coins"]) for s, b in buys) == [(1, "ORE", 1, 2), (2, "CLAY", 1, 2)]
assert res == (True, None) and tm[0].poll() is None                   # reported exactly once
ann = tm[0].finish(res)
assert ann["action"] == "BUILD" and ann["card_id"] == "Forge" and ann["cost_paid"]["coins"] == 0
assert sorted((b["from_seat"], b["resource"], b["qty"]) for b in ann["cost_paid"]["resources_bought"]) == [(1, "ORE", 1), (2, "CLAY", 1)]
assert (peers[0].me.coins, peers[1].me.coins, peers[2].me.coins) == (6, 5, 5)
assert [t for _, _, t, _ in net.sent].count(RESOURCE_QUERY) == 2 == [t for _, _, t, _ in net.sent].count(RESOURCE_BUY)
for p in peers[1:]:                                                    # others accept the announcement
    assert p.on_action_announce(0, ann) is None
print("1) buy ORE + CLAY from both neighbors, coins move correctly, ANNOUNCE accepted: OK")

# ---- 2. buyer discounts: West Trading Post (left = seat 2) makes CLAY cost 1 ----
peers, net, tm, now, recs = world(buyer_built=["West Trading Post"])
buys, res = run_buyer(peers, net, tm, now)
offers = {src: p for src, dst, t, p in net.sent if t == RESOURCE_OFFER}
assert offers[2]["price_per_unit"] == 1 and offers[1]["price_per_unit"] == 2
tm[0].finish(res)
assert (peers[0].me.coins, peers[1].me.coins, peers[2].me.coins) == (7, 5, 4)
print("2) seller prices the offer from the BUYER's board (West Trading Post): OK")

# ---- 3. neighbor silent: re-send once after 5 s, give up after 10 s, DISCARD + consensus hook ----
peers, net, tm, now, recs = world()
net.deaf.add((2, RESOURCE_QUERY))                                      # seat 2 never answers
tm[0].start(peers[0].prepare_resolve()); net.pump()
assert tm[0].poll() is None
now[0] = T_RESOURCE_TIMEOUT - 0.1; assert tm[0].poll() is None
now[0] = T_RESOURCE_TIMEOUT + 0.1; assert tm[0].poll() is None; net.pump()
assert sum(1 for s, d, t, p in net.sent if d == 2 and t == RESOURCE_QUERY) == 2, "query must be re-sent exactly once"
now[0] = 2 * T_RESOURCE_TIMEOUT - 0.1; assert tm[0].poll() is None
now[0] = 2 * T_RESOURCE_TIMEOUT + 0.2
res = tm[0].poll()
assert res == (False, 2)
assert not any(t == RESOURCE_BUY for _, _, t, _ in net.sent), "must not pay seat 1 for a build that is discarded"
ann = tm[0].finish(res)
assert ann["action"] == "DISCARD" and "card_id" not in ann and peers[0].me.coins == 13 and "Forge" not in peers[0].hand
assert recs[0].timeouts == [2] and peers[1].me.coins == 3
print("3) silent neighbor: 1 re-send, DISCARD (+3), no BUY sent, initiate_timeout_consensus(2): OK")

# ---- 4. first query lost, the re-send is answered: trade still succeeds ----
peers, net, tm, now, recs = world()
buys = peers[0].prepare_resolve(); tm[0].start(buys)
net.q = collections.deque(m for m in net.q if not (m[1] == 2 and m[2] == RESOURCE_QUERY))   # first query to seat 2 lost
net.pump(); now[0] = T_RESOURCE_TIMEOUT + 0.1
assert tm[0].poll() is None; net.pump()
res = tm[0].poll()
assert res == (True, None); tm[0].finish(res); assert peers[0].me.coins == 6 and recs[0].timeouts == []
print("4) lost RESOURCE_QUERY, re-send answered -> trade completes, no consensus triggered: OK")

# ---- 5. offer that contradicts our plan -> plain DISCARD, no consensus, no payment ----
for bad in ({"qty_available": 0, "price_per_unit": 2}, {"qty_available": 1, "price_per_unit": 3}):
    peers, net, tm, now, recs = world()
    real = peers[1].offer_for
    peers[1].offer_for = lambda buyer, res, real=real, bad=bad: {**real(buyer, res), **bad}
    buys, res = run_buyer(peers, net, tm, now)
    assert res == (False, None) and not any(t == RESOURCE_BUY for _, _, t, _ in net.sent)
    ann = tm[0].finish(res)
    assert ann["action"] == "DISCARD" and recs[0].timeouts == []
print("5) offer with too little qty / wrong price -> DISCARD without paying or blaming: OK")

# ---- 6. seller validation ----
errs = []
class D:
    def broadcast_error(self, code, seat, detail): errs.append((code, seat))
peers, net, tm, now, recs = world()
s = tm[1]; s.disconnects = D()
s.handle_query(0, {"resource": "ORE", "qty": 1}); net.pump() if False else None
net.q.clear()
c0 = peers[1].me.coins
s.handle_buy(0, {"resource": "ORE", "qty": 1, "coins": 1})            # underpays
s.handle_buy(0, {"resource": "ORE", "qty": 2, "coins": 4})            # more than offered
s.handle_buy(0, {"resource": "CLAY", "qty": 1, "coins": 2})           # never offered
s.handle_query(99, {"resource": "ORE", "qty": 1})                     # not a neighbor
s.handle_query(0, {"resource": "GOLD", "qty": 1}); s.handle_query(0, "junk"); s.handle_buy(0, None)
assert errs == [("MALFORMED_MESSAGE", 0), ("MALFORMED_MESSAGE", 0), ("OUT_OF_PHASE", 0), ("OUT_OF_PHASE", 99),
                ("MALFORMED_MESSAGE", 0), ("MALFORMED_MESSAGE", 0), ("MALFORMED_MESSAGE", 0)], errs
assert peers[1].me.coins == c0
s.handle_buy(0, {"resource": "ORE", "qty": 1, "coins": 2})            # the valid one is still accepted
assert peers[1].me.coins == c0 + 2
s.handle_buy(0, {"resource": "ORE", "qty": 1, "coins": 2})            # an offer pays out once
assert errs[-1] == ("OUT_OF_PHASE", 0) and peers[1].me.coins == c0 + 2
# the seller must answer even when it has none to sell
s.handle_query(0, {"resource": "WOOD", "qty": 1})
reply = [p for _, d, t, p in net.sent if t == RESOURCE_OFFER][-1]
assert reply == {"resource": "WOOD", "qty_available": 0, "price_per_unit": 2}, reply
print("6) seller rejects bad/unsolicited BUYs and non-neighbors, answers even with qty 0: OK")

# ---- 7. buyer ignores garbage and stray offers ----
peers, net, tm, now, recs = world()
tm[0].disconnects = D(); errs.clear()
tm[0].start(peers[0].prepare_resolve())
tm[0].handle_offer(1, "junk"); tm[0].handle_offer(1, {"resource": "ORE"})
tm[0].handle_offer(2, {"resource": "ORE", "qty_available": 1, "price_per_unit": 2})   # we asked seat 2 for CLAY, not ORE
assert errs == [("MALFORMED_MESSAGE", 1)] * 2 and tm[0].poll() is None
print("7) malformed / unexpected RESOURCE_OFFER ignored without crashing: OK")

# ---- 8. nothing to buy: poll completes immediately ----
peers, net, tm, now, recs = world(hand=("Lumber Yard", "Forge", "Marketplace"))
peers[0].choice = ("Lumber Yard", "BUILD")
tm[0].start(peers[0].prepare_resolve())
res = tm[0].poll()
assert res == (True, None) and net.sent == []
ann = tm[0].finish(res)
assert ann["card_id"] == "Lumber Yard" and ann["cost_paid"] == {"coins": 0, "resources_bought": []}
assert tm[0].poll() is None
print("8) build payable from own production: no messages, immediate success: OK")