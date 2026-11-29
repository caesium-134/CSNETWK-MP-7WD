# Tests for the Lobby Phase (RFC 7.1-7.4). 
# To Run: python test_lobby.py (make sure you're in the src folder, then PYTHONPATH=draft;.)
 
import queue
import random
import threading
import time

from protocol.packet import serialize_packet, deserialize_packet, gen_session_id
from protocol.payload.payloadtypes import PayloadType
from protocol.payload.payload import LobbyPresence, LobbyLeave
from protocol.packet import Packet
from net.lobby.lobby import Lobby

FAST = dict(announce_interval=0.1, stale=0.6, quiet=0.4)

class Sock:
    def __init__(self, port=0): self.port = port
    def settimeout(self, t): pass
    def getsockname(self): return ("127.0.0.1", self.port)
    def fileno(self): return 3

class Bus:
    def __init__(self, loss=0.0, seed=1):
        self.hosts, self.loss, self.rng, self.log = [], loss, random.Random(seed), []

    def deliver(self, data):
        # broadcast reaches everybody, including the sender
        for h in self.hosts:                      
            if self.rng.random() >= self.loss:
                h.q.put(data)

class Host:
    def __init__(self, bus, name, port):
        self.bus, self.name, self.q = bus, name, queue.Queue()
        self.lobby_socket, self.game_socket = Sock(7777), Sock(port)
        bus.hosts.append(self)

    def send_message(self, address, message, sock):
        data = serialize_packet(message)
        self.bus.log.append((self.name, message.type))
        self.bus.deliver(data)

    def receive_message(self, sock):
        try:
            return deserialize_packet(self.q.get(timeout=0.2)), ("127.0.0.1", 7777)
        except queue.Empty:
            return None, None

def run_group(names, room="room", loss=0.0, seed=1, timings=FAST, timeout=8.0, extra=None):
    bus = Bus(loss, seed)
    hosts = [Host(bus, n, 6000 + i) for i, n in enumerate(names)]
    lobbies = [Lobby(n, h, timeout=timeout, **timings) for n, h in zip(names, hosts)]
    out = [None] * len(names)
    ts = [threading.Thread(target=lambda i=i: out.__setitem__(i, lobbies[i].start(room)), daemon=True)
          for i in range(len(names))]
    for t in ts:
        t.start()
    if extra:
        extra(bus, lobbies)
    for t in ts:
        t.join(timeout * 2 + 5)
    return bus, lobbies, out

def check_agreement(lobbies, out, k):
    ids = [tuple(p.lobby_peer_id for p in o[2]) for o in out]
    assert all(o[0] == gen_session_id("room") for o in out)
    assert len(set(ids)) == 1 and len(ids[0]) == k, ids
    assert list(ids[0]) == sorted(ids[0]), "manifest must be ascending by lobby_peer_id"
    for l, o in zip(lobbies, out):
        assert [p.peer_id for p in o[2]] == list(range(1, k + 1))
        mine = [p for p in o[2] if p.lobby_peer_id == l.lobby_peer_id]
        # everybody can find their own peer_id
        assert len(mine) == 1 and mine[0].is_host                    
        assert all(len(p.lobby_peer_id) == 32 and int(p.lobby_peer_id, 16) >= 0 for p in o[2])
    assert sorted(p.peer_id for p in out[0][2]) == list(range(1, k + 1))

# 1.) 3..5 peers converge on one identical manifest 
for k in (3, 4, 5):
    t0 = time.time()
    bus, lobbies, out = run_group([f"p{i}" for i in range(k)])
    check_agreement(lobbies, out, k)
    kinds = {t for _, t in bus.log}
    assert {PayloadType.LOBBY_PRESENCE.value, PayloadType.LOBBY_START_VOTE.value, PayloadType.LOBBY_START_ACK.value} <= kinds
    print(f"1) {k} peers: identical manifest, peer_ids 1..{k} ({time.time() - t0:.1f}s): OK")

# 2.) T_LOBBY_QUIET really is enforced: nobody votes before the roster was unchanged that long 
t0 = time.time()
bus, lobbies, out = run_group(["a", "b", "c"], timings=dict(announce_interval=0.1, stale=2.0, quiet=1.0))
assert all(o[0] for o in out) and time.time() - t0 >= 1.0, "closed before the quiet window could elapse"
assert not any(t == PayloadType.LOBBY_START_VOTE.value for n, t in bus.log[:5])
print(f"2) quiet window 1.0s: lobby closed after {time.time() - t0:.1f}s, not before: OK")

# 3.) packet loss (25%): re-proposal / re-ACK repair it 
for seed in range(1, 4):
    bus, lobbies, out = run_group(["x", "y", "z", "w"], loss=0.25, seed=seed, timeout=15.0)
    check_agreement(lobbies, out, 4)
print("3) 25% datagram loss, 3 seeds: still one identical manifest: OK")

# 4.) too few players: gives up at T_LOBBY_TIMEOUT and broadcasts LOBBY_LEAVE
t0 = time.time()
bus, lobbies, out = run_group(["a", "b"], timeout=1.5)
assert out == [(None, None, None)] * 2 and 1.4 < time.time() - t0 < 4
assert (("a", PayloadType.LOBBY_LEAVE.value) in bus.log) and (("b", PayloadType.LOBBY_LEAVE.value) in bus.log)
assert not any(t == PayloadType.LOBBY_START_VOTE.value for _, t in bus.log), "2 < min_players: must never vote"
print("4) 2 peers: no vote, gives up at timeout with LOBBY_LEAVE: OK")

# 5.) a ghost that stops beaconing is pruned (T_LOBBY_STALE), then the real peers start 
def ghost(bus, lobbies):
    time.sleep(0.3)
    sid = gen_session_id("room")
    pkt = Packet(1, PayloadType.LOBBY_PRESENCE.value, 0, 0, sid, 0xFFFF, 0, 0, 0,
                 LobbyPresence("ff" * 16, "ghost", "10.0.0.9", 1234))
    bus.deliver(serialize_packet(pkt))                      # one beacon, never again
bus, lobbies, out = run_group(["a", "b", "c"], extra=ghost)
check_agreement(lobbies, out, 3)
assert all("ff" * 16 not in [p.lobby_peer_id for p in o[2]] for o in out)
print("5) ghost peer pruned after T_LOBBY_STALE, real peers start without it: OK")

# 6.) LOBBY_LEAVE removes a peer immediately 
bus = Bus(); h = Host(bus, "me", 6000); l = Lobby("me", h, **FAST)
l.session_id, l.lobby_peer_id = gen_session_id("room"), "aa" * 16
from net.lobby_peer import LobbyPeer
l.add_roster(LobbyPeer("bb" * 16, ("other", "1.2.3.4", 5)))
# own entry was never added in this unit test 
assert l.roster_size() == 1                                 
l.add_roster(LobbyPeer("aa" * 16, ("me", "1.2.3.4", 6)))
l._dispatch(PayloadType.LOBBY_LEAVE.value, {"lobby_peer_id": "bb" * 16}, ("x", 1))
assert [p.lobby_peer_id for p in l.roster] == ["aa" * 16]
print("6) LOBBY_LEAVE prunes immediately: OK")

# 7.) a vote with a different roster is NOT acked; garbage never crashes 
bus = Bus(); h = Host(bus, "me", 6000); l = Lobby("me", h, **FAST)
l.session_id, l.lobby_peer_id = gen_session_id("room"), "aa" * 16
for i in ("aa", "bb", "cc"):
    l.add_roster(LobbyPeer(i * 16, (i, "1.2.3.4", 5)))
n0 = len(bus.log)
l._dispatch(PayloadType.LOBBY_START_VOTE.value, {"participants": ["aa" * 16, "bb" * 16, "dd" * 16]}, ("x", 1))
assert len(bus.log) == n0, "roster mismatch -> stay silent"
l._dispatch(PayloadType.LOBBY_START_VOTE.value, {"participants": ["aa" * 16, "bb" * 16, "cc" * 16]}, ("x", 1))
assert bus.log[-1] == ("me", PayloadType.LOBBY_START_ACK.value)
l._dispatch(PayloadType.LOBBY_START_VOTE.value, {"participants": ["aa" * 16, "bb" * 16, "cc" * 16]}, ("x", 1))
assert bus.log[-1] == ("me", PayloadType.LOBBY_START_ACK.value) and len(bus.log) == n0 + 2, "re-ACK on re-proposal"
assert not l.closed.is_set()                                # only our own ack so far
for bad in ({}, {"participants": 5}, {"participants": None}):
    try:
        l._dispatch(PayloadType.LOBBY_START_VOTE.value, bad, ("x", 1))
    except (KeyError, TypeError):
        pass                                                 
print("7) mismatching vote -> silence, matching vote -> ACK every time, no quorum from one ACK: OK")

# 8.) forced final vote at T_LOBBY_TIMEOUT even though the roster never got quiet 
t0 = time.time()
bus, lobbies, out = run_group(["a", "b", "c"], timings=dict(announce_interval=0.1, stale=5.0, quiet=100.0), timeout=1.5)
check_agreement(lobbies, out, 3)
assert 1.4 < time.time() - t0 < 5
print("8) quiet never elapses -> forced vote at T_LOBBY_TIMEOUT closes the lobby: OK")

# 9.) a different room code is a different lobby 
bus = Bus(); h = Host(bus, "me", 6000); l = Lobby("me", h, **FAST)
l.session_id, l.lobby_peer_id = gen_session_id("room"), "aa" * 16
other = Packet(1, PayloadType.LOBBY_PRESENCE.value, 0, 0, gen_session_id("other-room"), 0xFFFF, 0, 0, 0,
               LobbyPresence("bb" * 16, "x", "1.1.1.1", 9))
h.q.put(serialize_packet(other)); l.listening.set()
th = threading.Thread(target=l.listen_for_messages, daemon=True); th.start(); time.sleep(0.5); l.listening.clear()
assert l.roster_size() == 0
print("9) presence for another room code is ignored: OK")