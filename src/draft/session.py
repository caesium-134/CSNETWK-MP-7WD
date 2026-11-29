# natt
"""
Game Session Driver 

-- Session(name, peer_host, session_id, manifest, my_lobby_peer_id, db, wonders).run()

Order of events:  
HELLO / HELLO_ACK  
    ->  randomness ceremony  
        ->  3 Ages x 6 draft turns (commit, reveal, trade, announce, hand pass)  
            ->  AGE_END military 
                ->  SCORE_REPORT / GAME_END.

Connects the modules:
    seed.SeedCeremony (Natt), trading.TradeManager (Natt), turn.DraftPeer (Zed), state.GameState (Zed)
    protocol.disconnect_errors.DisconnectManager (Nori), protocol.military_scoring.ScoringManager (Nori)
    peer_channel (mirai), chat_manager (mirai)

NOTE: 
- GameNet below is a stand-in for per-peer channel layer (RFC section 6); need to be replaced  
- plain UDP unicast to every peer, NO sequence-number ARQ, no retransmission, no reordering buffer 
- fine on a LAN / localhost, not RFC-conforming under loss 
- needs: broadcast(type, payload), send(seat, type, payload),
- ping(seat) -> bool, and an inbox of (type, sender_peer_id, payload).
- messages that arrive "too early" (faster peer already on the next turn, HAND_PASS before prev user sends theirs, reveal before commits, etc.) are parked in self.deferred and re-tried; bc handlers answer OUT_OF_PHASE instead of buffering.
"""

import dataclasses
import queue
import random
import sys
import threading
import time

from protocol.packet import Packet
from protocol.timings import T_TURN_TIMEOUT, T_RESOURCE_TIMEOUT, T_SCORE_TIMEOUT, T_JOIN_TIMEOUT
from net.chat import ChatManager
from net.peer_channel import PeerChannel, FLAG_ACK

def _load_modules():
    import importlib
    import importlib.util
    import os
    import sys
    try:
        return (importlib.import_module("protocol.disconnect_errors"),
                importlib.import_module("protocol.military_scoring"))
    except ModuleNotFoundError:
        pass
    # src folder w main.py
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))          
    found = {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "venv", ".venv", "node_modules")]
        for name in ("disconnect_errors", "military_scoring"):
            if name + ".py" in files and name not in found:
                found[name] = os.path.join(folder, name + ".py")
    missing = [n for n in ("disconnect_errors", "military_scoring") if n not in found]
    if missing:
        raise ModuleNotFoundError(
            "Crucial file(s) not found anywhere under %s: %s.py. Add them to src/protocol/ "
            "(disconnect_errors.py and military_scoring.py)." % (root, ".py, ".join(missing)))
    import protocol
    mods = {}
    for name in ("disconnect_errors", "military_scoring"):         
        # path to disconnect_errors              
        rel = os.path.relpath(found[name][:-3], root).replace(os.sep, ".")      
        try:
            # real dotted path, if importable
            mod = importlib.import_module(rel)                                  
        except ModuleNotFoundError:
            spec = importlib.util.spec_from_file_location(rel, found[name])
            mod = importlib.util.module_from_spec(spec)
            sys.modules[rel] = mod
            spec.loader.exec_module(mod)
        # under the name the code expects
        sys.modules["protocol." + name] = mod                                   
        setattr(protocol, name, mod)
        mods[name] = mod
    print("[session] loaded modules from " + os.path.dirname(found["disconnect_errors"]))
    return mods["disconnect_errors"], mods["military_scoring"]


DisconnectManager = _load_modules()[0].DisconnectManager
ScoringManager = sys.modules["protocol.military_scoring"].ScoringManager

from seed import SeedCeremony
from trading import TradeManager
from turn import DraftPeer
from state import GameState, ManagerHooks, SeatRecord
from draft import deal_hands

SeatRecord.__getitem__ = lambda self, key: getattr(self, key)
SeatRecord.__setitem__ = lambda self, key, value: setattr(self, key, value)

HELLO, HELLO_ACK, SEED_COMMIT, SEED_REVEAL, RING_CONFIRM = 0x05, 0x06, 0x07, 0x08, 0x09
CARD_COMMIT, CARD_REVEAL, ACTION_ANNOUNCE, HAND_PASS = 0x0A, 0x0B, 0x0C, 0x0D
RESOURCE_QUERY, RESOURCE_OFFER, RESOURCE_BUY = 0x0E, 0x0F, 0x10
AGE_END, SCORE_REPORT, GAME_END, ERROR, PING, PONG, DISCONNECT = 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17
DIRECT_MESSAGE, GROUP_MESSAGE = 0x18, 0x19
# num of secs a parked message is retried before dropping
DEFER_FOR = 30.0                    

class SessionAborted(Exception):
    pass

# MINIMAL TRANSPORT (STAND-IN ONLY)
class GameNet:
    def __init__(self, peer_host, session_id, my_id, addrs):
        self.host, self.sid, self.my_id, self.addrs = peer_host, session_id, my_id, dict(addrs)
        self.seat_to_peer = {}
        self.inbox = queue.Queue()
        self.running = threading.Event()
        self._pongs = {}
        
        # peer channels
        self.channels = {pid: PeerChannel(pid, a) for pid, a in self.addrs.items() if pid != my_id}
        self.exhausted = queue.Queue() 
        self.on_chat = None

    def start(self):
        self.running.set()
        try:
            self.host.game_socket.settimeout(0.1)
        except AttributeError:
            pass
        threading.Thread(target=self._receive_loop, daemon=True).start()
        threading.Thread(target=self._retransmit_loop, daemon=True).start()

    def stop(self):
        self.running.clear()

    def drop_peer(self, pid):                   # call wherever you del/filter self.addrs
        self.addrs.pop(pid, None)
        self.channels.pop(pid, None)

    def _send_peer(self, peer_id, typ, payload, reliable=True):
        ch = self.channels.get(peer_id)
        if ch is None:
            return
        try:
            ch.send_packet(self.host, self.sid, self.my_id, typ, payload, reliable=reliable)
        except Exception:
            import traceback; traceback.print_exc()

    def broadcast(self, typ, payload):
        for pid in list(self.channels):
            self._send_peer(pid, typ, payload)

    def send(self, seat, typ, payload):
        self._send_peer(self.seat_to_peer[seat], typ, payload)

    def ping(self, seat) -> bool:
        stamp = int(time.monotonic() * 1000) + random.randint(0, 999)
        ev = threading.Event()
        self._pongs[stamp] = ev
        self._send_peer(self.seat_to_peer[seat], PING, {"sent_at_ms": stamp}, reliable=False)
        ok = ev.wait(T_RESOURCE_TIMEOUT)
        self._pongs.pop(stamp, None)
        return ok

    def _retransmit_loop(self):
        while self.running.is_set():
            for pid, ch in list(self.channels.items()):
                if ch.tick_retransmit(self.host):
                    self.exhausted.put(pid)
            time.sleep(0.05)

    def _receive_loop(self):
        while self.running.is_set():
            try:
                msg, addr = self.host.receive_message(self.host.game_socket)
                if msg is None:
                    continue                
                if msg.session_id != self.sid:
                    continue
                ch = self.channels.get(msg.sender_peer_id)
                if ch is None:
                    continue
                is_ack = bool((msg.flags or 0) & FLAG_ACK)
                if not is_ack and msg.type in (PING, PONG):
                    p = msg.payload
                    if not isinstance(p, dict):
                        continue
                    if msg.type == PING:
                        self._send_peer(msg.sender_peer_id, PONG,
                                        {"echo_sent_at_ms": p.get("sent_at_ms", 0)}, reliable=False)
                    else:
                        ev = self._pongs.get(p.get("echo_sent_at_ms"))
                        if ev:
                            ev.set()
                    continue
                for item in ch.on_incoming(self.host, self.sid, self.my_id, msg):
                    if item[0] in (DIRECT_MESSAGE, GROUP_MESSAGE) and self.on_chat:
                        self.on_chat(item[1], item[0], item[2])
                    else:
                        self.inbox.put(item)
            except Exception:
                import traceback
                traceback.print_exc()

# SESSION
class Session:
    def __init__(self, name, peer_host, session_id, manifest, my_lobby_peer_id, db, wonders,
                 chooser=None, use_sides=False, min_players=3):
        self.name, self.db, self.wonders, self.chooser = name, db, wonders, chooser
        self.use_sides, self.min_players = use_sides, min_players
        me = next(p for p in manifest if p.lobby_peer_id == my_lobby_peer_id)
        self.my_id = me.peer_id
        addrs = {p.peer_id: (p.addr, p.port) for p in manifest}
        self.net = GameNet(peer_host, session_id, self.my_id, addrs)
        # (type, sender, payload, first_seen)
        self.deferred = []                                
        self.hello_acks = set()
        self.ceremony = self.result = None
        self.peer = self.trade = self.scoring = self.disconnects = self.state = None
        self.seat_of = {}
        self.announced, self.accept_pass, self.pass_received = set(), False, False
        # last Age whose turn 6 we finished (peer.end_age() called). AGE_END messages for a later Age are
        # parked until then, so the sender's wonder bonus builds (extra red cards) are already in our log.
        self.age_closed = 0
        self.final = None

        # chat manager
        self.chat = ChatManager(self.net, self.my_id, lambda: self.seat_of, manual=chooser is not None)
        self.net.on_chat = self.chat.handle
 
    def log(self, text):
        print(f"[{self.name}] {text}")

    def step(self, block=0.02):
        while True:
            try:
                pid = self.net.exhausted.get_nowait()
            except queue.Empty:
                break
            seat = self.seat_of.get(pid)
            if seat is not None and self.disconnects:
                self.disconnects.initiate_timeout_consensus(seat)
        try:
            item = self.net.inbox.get(timeout=block)
        except queue.Empty:
            item = None
        while item is not None:
            typ, sender, payload = item
            if any(d[1] == sender for d in self.deferred) or not self.process(typ, sender, payload):
                self.deferred.append((typ, sender, payload, time.monotonic()))
            try:
                item = self.net.inbox.get_nowait()
            except queue.Empty:
                item = None
        self.replay()
        if self.ceremony:
            self.ceremony.tick()
        if self.disconnects:
            self.disconnects.tick()
            self.scoring.tick()

    def replay(self):
        if not self.deferred:
            return
        now, keep, stuck = time.monotonic(), [], set()
        for typ, sender, payload, t0 in self.deferred:
            if sender not in stuck and self.process(typ, sender, payload):
                continue
            # later messages of this sender wait behind it
            stuck.add(sender)                                 
            if now - t0 < DEFER_FOR:
                keep.append((typ, sender, payload, t0))
            else:
                self.log(f"dropping stale message type 0x{typ:02X} from peer {sender}")
        self.deferred = keep

    def wait(self, cond, timeout=None, what=""):
        """Run the loop until cond() is true. Returns False on timeout."""
        end = None if timeout is None else time.monotonic() + timeout
        while not cond():
            if self.disconnects and self.disconnects.aborted:
                raise SessionAborted("quorum lost")
            if self.ceremony and self.ceremony.phase == "ABORTED":
                raise SessionAborted("too few players in the randomness ceremony")
            if end is not None and time.monotonic() > end:
                if what:
                    self.log(f"timeout waiting for {what}")
                return False
            self.step()
        return True

    # message routing
    def _cur(self):
        return (self.peer.age, self.peer.turn)

    def process(self, typ, sender, p):
        """Handle one message. Returns False to park it and retry later."""
        if typ == HELLO:
            self.net._send_peer(sender, HELLO_ACK, {})
            return True
        if typ == HELLO_ACK:
            self.hello_acks.add(sender)
            return True
        if typ in (SEED_COMMIT, SEED_REVEAL, RING_CONFIRM):
            if self.ceremony is None:
                return False
            {SEED_COMMIT: self.ceremony.handle_seed_commit, SEED_REVEAL: self.ceremony.handle_seed_reveal,
             RING_CONFIRM: self.ceremony.handle_ring_confirm}[typ](sender, p)
            return True
        # chat never touches game state (RFC 7.12)
        if typ in (DIRECT_MESSAGE, GROUP_MESSAGE):        
            print(f"[chat {'DM' if typ == DIRECT_MESSAGE else 'GM'}] peer {sender}: {p.get('text')}")
            self.chat.handle(sender, typ, p)
            return True
        # game objects not built yet
        if self.peer is None:
            return False                                  
        seat = self.seat_of.get(sender)
        # not part of this session
        if seat is None:
            return True                                   
        try:
            return self._game_message(typ, seat, p)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as e:
            self.disconnects.broadcast_error("MALFORMED_MESSAGE", seat, f"type 0x{typ:02X}: {e!r}")
            return True

    def _game_message(self, typ, seat, p):
        peer = self.peer
        if typ in (CARD_COMMIT, CARD_REVEAL, ACTION_ANNOUNCE, HAND_PASS):
            key = (p["age"], p["turn"])
            # if a faster peer is a turn ahead
            if key > self._cur():
                return False      
            # stale duplicate. EXCEPTION: a wonder bonus build (Halikarnassus / Babylon B) is a SECOND
            # ACTION_ANNOUNCE of its turn and may reach a fast peer after it moved on; dropping it would
            # leave that peer's copy of the sender's tableau permanently different, so still apply it.
            if key < self._cur():
                if not (typ == ACTION_ANNOUNCE and isinstance(p, dict) and p.get("bonus")):
                    return True
        if typ == CARD_COMMIT:
            peer.on_card_commit(seat, p)
        elif typ == CARD_REVEAL:
            err = peer.on_card_reveal(seat, p)
            # commit has not been processed yet
            if err == "OUT_OF_PHASE":
                return False                              
            if err == "COMMITMENT_MISMATCH":
                self.disconnects.broadcast_error("COMMITMENT_MISMATCH", seat, "CARD_REVEAL does not match CARD_COMMIT")
        elif typ == ACTION_ANNOUNCE:
            err = peer.on_action_announce(seat, p)
            self.announced.add(seat)
            if err == "PROTOCOL_VIOLATION":
                self.log(f"PROTOCOL_VIOLATION by seat {seat}: illegal zero-cost build")
                self.disconnects.mark_peer_disconnected(seat, "PROTOCOL_VIOLATION")
        elif typ == HAND_PASS:
            # would overwrite the hand that has the next turn 
            if not self.accept_pass:
                return False                             
            if peer.on_hand_pass(seat, p) is None:
                self.pass_received = True
        elif typ == RESOURCE_QUERY:
            self.trade.handle_query(seat, p)
        elif typ == RESOURCE_OFFER:
            self.trade.handle_offer(seat, p)
        elif typ == RESOURCE_BUY:
            self.trade.handle_buy(seat, p)
        elif typ == AGE_END:
            # shields include bonus builds, so wait until our own turn 6 of that Age is fully processed
            age = p.get("age") if isinstance(p, dict) else None
            if isinstance(age, int) and not isinstance(age, bool) and age > self.age_closed:
                return False
            self.scoring.handle_age_end(seat, p)
        elif typ == SCORE_REPORT:
            # others' exact coins are unknowable from public data (wonder-stage purchases are private, RFC 12.2),
            # take them from the report itself: 3 coins per treasury point. NOTE: Limitation for the README.
            if isinstance(p, dict) and isinstance(p.get("treasury"), int):
                self.state.log[seat].coins = p["treasury"] * 3
            self.scoring.handle_score_report(seat, p)
        elif typ == GAME_END:
            self.log(f"GAME_END from seat {seat}: winner seat {p.get('winner_seat')}")
        elif typ == ERROR:
            self.disconnects.handle_received_error(seat, p)
        elif typ == DISCONNECT:
            self.disconnects.handle_disconnect(seat, p)
        return True

    # phases
    def run(self):
        self.net.start()
        try:
            self._hello()
            self._ceremony()
            self._build_game()
            self.chat.start()
            for age in (1, 2, 3):
                self.peer.hand = deal_hands(self.decks[age], self.result.k)[self.result.my_seat]
                for turn in range(1, 7):
                    self._turn(age, turn)
                self.log(f"Age {age} done, resolving military...")
                # -> ScoringManager.start_age_end -> AGE_END broadcast
                self.peer.end_age()
                self.age_closed = age
                self.wait(lambda: self.scoring.pending_age is None, T_SCORE_TIMEOUT + 10, "AGE_END from everyone")
            self.wait(lambda: self.scoring.game_ended, T_SCORE_TIMEOUT + 5, "SCORE_REPORT from everyone")
            return self._finish()
        except SessionAborted as e:
            self.log(f"SESSION ABORTED: {e}")
            return None
        finally:
            self.net.stop()

    def _hello(self):
        # RFC 7.5: HELLO every peer, wait for every HELLO_ACK, drop who stays silent after T_JOIN_TIMEOUT 
        others = set(self.net.addrs) - {self.my_id}
        end, last = time.monotonic() + T_JOIN_TIMEOUT, 0.0
        while not others <= self.hello_acks:
            if time.monotonic() > end:
                break
            # no ARQ here; just repeat until answered
            if time.monotonic() - last > 0.5:             
                self.net.broadcast(HELLO, {})
                last = time.monotonic()
            self.step()
        for pid in others - self.hello_acks:
            self.log(f"Peer {pid} never answered HELLO: dropped")
            del self.net.addrs[pid]
        if len(self.net.addrs) < self.min_players:
            raise SessionAborted("Fewer than min_players answered HELLO")
        self.log("All channels up")
        # last nudge for peers still waiting for ACK
        self.net.broadcast(HELLO, {})                     

    def _ceremony(self):
        self.ceremony = SeedCeremony(self.net, self.my_id, list(self.net.addrs), self.wonders, self.db,
                                     use_sides=self.use_sides, min_players=self.min_players,
                                     on_drop=lambda pid, why: self.log(f"Ceremony dropped peer {pid} ({why})"))
        self.ceremony.start()
        if not self.wait(lambda: self.ceremony.phase == "DONE", 3 * 10 + 5, "Randomness Ceremony"):
            raise SessionAborted("Randomness ceremony did not finish.")
        r = self.result = self.ceremony.result
        self.log(f"Ceremony done: Seat {r.my_seat}/{r.k} | Wonder {r.boards[r.my_seat][0]} | Side {r.boards[r.my_seat][1]}")

    def _build_game(self):
        r = self.result
        self.seat_of = r.seat_of
        self.net.seat_to_peer = dict(enumerate(r.ring))
        self.net.addrs = {pid: a for pid, a in self.net.addrs.items() if pid in r.seat_of}
        self.state = GameState(r.my_seat, range(r.k), min_players=self.min_players)
        self.disconnects = DisconnectManager(self.net, self.state)
        self.scoring = ScoringManager(self.net, self.state, self.disconnects)
        hooks = ManagerHooks(self.disconnects, self.scoring)
        self.peer = DraftPeer(r.my_seat, r.k, r.board_objects(self.wonders), self.db, chooser=self.chooser,
                              state=self.state, hooks=hooks)
        self.trade = TradeManager(self.net, self.peer, self.disconnects)
        # Guild VP (Strategists Guild counts defeat tokens) are only final once Age III military is resolved.
        # ScoringManager broadcasts our SCORE_REPORT the moment that happens, so recompute the public log first.
        scoring_start = self.scoring._start_scoring

        def start_scoring_with_fresh_log():
            self.peer._refresh()                      # state.refresh(tabs) + our exact coins
            scoring_start()
        self.scoring._start_scoring = start_scoring_with_fresh_log
        self.decks = r.decks(self.db)
        # parked early messages are retried by replay()
        self.deferred = [d for d in self.deferred]        

    def _turn(self, age, turn):
        peer, seat = self.peer, self.result.my_seat
        self.accept_pass = self.pass_received = False
        self.announced = set()
        commit = peer.begin_turn(age, turn)
        self.trade.new_turn()
        self.net.broadcast(CARD_COMMIT, commit)
        peer.on_card_commit(seat, commit)
        
        # RFC 7.8 step 2
        self.wait(lambda: peer.poll_barrier() is not None, None, "")            
        reveal = peer.make_reveal()
        self.net.broadcast(CARD_REVEAL, reveal)
        peer.on_card_reveal(seat, reveal)
        self.wait(peer.reveals_complete, T_TURN_TIMEOUT, "CARD_REVEAL from everyone")
        
        # RFC 7.9
        self.trade.start(peer.prepare_resolve())                                  
        holder = []
        self.wait(lambda: holder.append(self.trade.poll()) or holder[-1] is not None, None, "")
        ann = self.trade.finish(holder[-1])
        self.net.broadcast(ACTION_ANNOUNCE, ann)
        peer.on_action_announce(seat, ann)
        self.announced.add(seat)
        # Wonder bonus build (Halikarnassus, Babylon B turn 6): a SECOND ACTION_ANNOUNCE, delivered 
        # It must go out before our HAND_PASS so the neighbor doesn't move on without it 
        bonus = peer.bonus_action()
        if bonus:
            self.net.broadcast(ACTION_ANNOUNCE, bonus)
            peer.on_action_announce(seat, bonus)
            self.log(f"Age {age} Turn {turn}: bonus build {bonus['card_id']} ({bonus['bonus']})")
            print()
        self.wait(lambda: self.state.live_peers <= self.announced, T_TURN_TIMEOUT, "ACTION_ANNOUNCE from everyone")
        
        # RFC 7.8 step 6
        dest, payload = peer.make_hand_pass()                                     
        self.net.send(dest, HAND_PASS, payload)
        self.accept_pass = True
        self.wait(lambda: self.pass_received or self.peer.left == seat, T_TURN_TIMEOUT * 2, "HAND_PASS from neighbor")
        c = peer.me
        self.log(f"Age {age} turn {turn}: {ann['action']:<12} {ann.get('card_id', ''):<22} coins={c.coins}")

    def _finish(self):
        s = self.scoring
        rows = sorted(({"seat": q, **s.compute_score(q), "coins": self.state.log[q].coins}
                       for q in self.state.live_peers), key=lambda x: (-x["total"], -(x["coins"] or 0), x["seat"]))
        self.final = rows
        print("\n=========== FINAL SCORES ===========")
        for i, row in enumerate(rows, 1):
            mark = "  <== you" if row["seat"] == self.result.my_seat else ""
            parts = " ".join(f"{k}={row[k]}" for k in ("military", "treasury", "wonder", "civilian",
                                                            "scientific", "commercial", "guilds"))
            print(f"{i}. seat {row['seat']}  total {row['total']:>3}   {parts}{mark}")
        print(f"Winner: seat {rows[0]['seat']}")
        return rows