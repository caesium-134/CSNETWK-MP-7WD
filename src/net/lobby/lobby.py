# magoo / natt 
"""
Lobby Phase, RFC 7.1 - 7.4.   
Lobby(name, peer_host).start(room_code)  ->  (session_id, peer_host, manifest)

NOTE (for README):
- LOBBY_START_ACK carries {"participants_hash", "lobby_peer_id"} 
    participants_hash is the RFC field name (8.3 0x04)
    lobby_peer_id is an EXTENSION (RFC 8.3: unknown fields are ignored) used
    only to count each acker once; an ACK without it is counted once per source address 
- participants_hash = SHA256(" ".join(sorted ids)) via packet.gen_participant_hash
    RFC only says "SHA256 of that list", so check the encoding when you test against another group 
- lobby_peer_id is 32 lowercase hex chars (RFC 8.2), generated here with secrets.token_hex(16).
- old stdin "start" command is gone: proposing is automatic (RFC 7.4).
- all timers are constructor arguments (RFC section 10: SHOULD be configurable).
"""
import secrets
import socket
import threading
import time
from dataclasses import dataclass

from protocol.packet import *
from net.lobby_peer import *
from protocol.payload.payload import *
from protocol.payload.payloadtypes import *
from protocol.timings import *
from protocol.configs import *

@dataclass
class LobbyStartAckMsg(Payload):
    participants_hash: str      # RFC 8.3 0x04
    lobby_peer_id: str          # extension, see module docstring

def local_ip():
    # LAN address other peers can reach (what goes into LOBBY_PRESENCE.host); sends nothing 
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Lobby():
    def __init__(self, name, peer_host, announce_interval=T_LOBBY_ANNOUNCE_INTERVAL, stale=T_LOBBY_STALE,
                 quiet=T_LOBBY_QUIET, timeout=T_LOBBY_TIMEOUT, min_players=MIN, max_players=MAX,
                 advertise_host=None, linger=None):
        self.hostname = name
        self.peer_host = peer_host
        self.announce_interval, self.stale, self.quiet, self.timeout = announce_interval, stale, quiet, timeout
        self.min_players, self.max_players = min_players, max_players
        self.advertise_host = advertise_host
        self.linger = 5 * quiet if linger is None else linger

        self.session_id = None
        self.lobby_peer_id = None
        
        # LobbyPeer, kept sorted by lobby_peer_id
        self.roster = []                                 
        self.roster_lock = threading.RLock()
        
        # T_LOBBY_QUIET: last time the roster CHANGED
        self.roster_timer = time.monotonic()              
        self.last_vote = 0.0
        
        # participants_hash -> set of ack keys
        self.acks = {}                                   
        self.manifest = None

        self.threads = []
        # presence beacon runs while set
        self.searching = threading.Event() 
        # listener runs while set              
        self.listening = threading.Event() 
        # LOBBY_START_ACK quorum reached               
        self.closed = threading.Event()                   

    def start(self, room_code):
        print("Entering Lobby Phase")
        self.session_id = gen_session_id(room_code)
        self.lobby_peer_id = secrets.token_hex(16)
        try:
            self.peer_host.lobby_socket.settimeout(0.2)    
        except AttributeError:
            pass

        me = LobbyPeer(self.lobby_peer_id, (self.hostname, self.advertise_host or local_ip(),
                                            self.peer_host.game_socket.getsockname()[1]))
        me.set_host(True)
        self.add_roster(me)

        self.searching.set()
        self.listening.set()
        self.threads = [threading.Thread(target=self.broadcast_lobby, daemon=True),
                        threading.Thread(target=self.listen_for_messages, daemon=True)]
        for t in self.threads:
            t.start()

        t0, forced_at = time.monotonic(), None
        try:
            while not self.closed.is_set():
                now = time.monotonic()
                self.cull_inactive()
                n = self.roster_size()
                if forced_at is None:
                    # T_LOBBY_TIMEOUT (7.4)
                    if now - t0 >= self.timeout:                       
                        if n < self.min_players:
                            print("Lobby duration expired with too few players. Giving up.")
                            break
                        print("Lobby duration expired. Forcing a final start vote...")
                        forced_at = now
                        self.propose()
                    elif (self.min_players <= n <= self.max_players
                          and now - self.roster_timer >= self.quiet       
                          and now - self.last_vote >= self.quiet):        
                        self.propose()
                else:                                                     
                    if now - forced_at >= self.timeout:
                        print("Forced start vote was not agreed. Giving up.")
                        break
                    if now - self.last_vote >= self.quiet:                
                        self.propose()
                self.closed.wait(0.1)
        except KeyboardInterrupt:
            print("\nLobby interrupted by user")

        if not self.closed.is_set():
            self.searching.clear()                                        
            self.leave_lobby()
            self.listening.clear()
            print("Ending Lobby Phase (no session)")
            return None, None, None

        def stop_helping():
            self.searching.clear()
            self.listening.clear()
        timer = threading.Timer(self.linger, stop_helping)
        timer.daemon = True
        timer.start()
        print("Ending Lobby Phase")
        return self.session_id, self.peer_host, self.manifest

    # sending
    def _send(self, ptype, payload):
        packet = Packet(ver=1, type=ptype.value, flags=0, reserved=0, session_id=self.session_id,
                        sender_peer_id=0xFFFF, payload_length=0, seq_num=0, ack_num=0, payload=payload)
        sock = self.peer_host.lobby_socket
        if sock is None:                                   
            return
        self.peer_host.send_message(("<broadcast>", LOBBY_PORT), packet, sock)

    def broadcast_lobby(self):
        # LOBBY_PRESENCE every T_LOBBY_ANNOUNCE_INTERVAL 
        with self.roster_lock:
            me = next(p for p in self.roster if p.lobby_peer_id == self.lobby_peer_id)
        while self.searching.is_set():
            self._send(PayloadType.LOBBY_PRESENCE,
                       LobbyPresence(lobby_peer_id=self.lobby_peer_id, display_name=self.hostname,
                                     host=me.addr, port=me.port))
            time.sleep(self.announce_interval)            

    def leave_lobby(self):
        # LOBBY_LEAVE, 3 times because it is best-effort (the stale timer is the fallback) 
        try:
            for _ in range(3):
                self._send(PayloadType.LOBBY_LEAVE, LobbyLeave(lobby_peer_id=self.lobby_peer_id))
                time.sleep(0.05)
        except Exception:
            pass

    def propose(self):
        # Broadcast LOBBY_START_VOTE for the current roster (and count our own agreement) 
        with self.roster_lock:
            ids = self._ids()
        h = gen_participant_hash(ids)
        self.last_vote = time.monotonic()
        self._add_ack(h, self.lobby_peer_id)
        self._send(PayloadType.LOBBY_START_VOTE, LobbyStartVote(participants=ids))
        self.ack_start_vote(h)
        self._check_close()

    def _add_ack(self, participants_hash, key):
        with self.roster_lock:                            # listener thread and main loop both touch acks
            self.acks.setdefault(participants_hash, set()).add(key)

    def ack_start_vote(self, participants_hash):
        self._send(PayloadType.LOBBY_START_ACK,
                   LobbyStartAckMsg(participants_hash=participants_hash, lobby_peer_id=self.lobby_peer_id))

    # receiving
    def listen_for_messages(self):
        while self.listening.is_set():
            data, addr = self.peer_host.receive_message(self.peer_host.lobby_socket)
            if data is None or addr is None:
                time.sleep(0.01)                          
                continue
            try:
                if data.session_id != self.session_id or not isinstance(data.payload, dict):
                    continue
                self._dispatch(data.type, data.payload, addr)
            except (KeyError, TypeError, ValueError, AttributeError) as e:
                print(f"Ignoring malformed lobby message: {e!r}")      

    def _dispatch(self, mtype, payload, addr):
        if mtype == PayloadType.LOBBY_PRESENCE.value:
            if self.closed.is_set() or payload["lobby_peer_id"] == self.lobby_peer_id:
                return
            peer = LobbyPeer(payload["lobby_peer_id"], (payload["display_name"], payload["host"], payload["port"]))
            self.add_roster(peer)

        elif mtype == PayloadType.LOBBY_LEAVE.value:
            if not self.closed.is_set():
                self.remove_roster(payload["lobby_peer_id"])

        elif mtype == PayloadType.LOBBY_START_VOTE.value:
            participants = payload["participants"]
            with self.roster_lock:
                ids = self._ids()
            # only a peer whose roster is IDENTICAL acks; anybody else stays silent (7.4)
            if sorted(participants) == ids and self.min_players <= len(ids) <= self.max_players:
                h = gen_participant_hash(ids)
                self._add_ack(h, self.lobby_peer_id)
                self.ack_start_vote(h)                     
                self._check_close()

        elif mtype == PayloadType.LOBBY_START_ACK.value:
            h = payload.get("participants_hash")
            who = payload.get("lobby_peer_id")
            key = who if isinstance(who, str) else f"addr:{addr}"
            if isinstance(h, str):
                self._add_ack(h, key)
                self._check_close()

    def _check_close(self):
        # CLOSED once every lobby_peer_id of roster acked the roster's hash  
        if self.closed.is_set():
            return
        with self.roster_lock:
            ids = self._ids()
            if not (self.min_players <= len(ids) <= self.max_players):
                return
            keys = self.acks.get(gen_participant_hash(ids), set())
            counted = {k for k in keys if k in ids or k.startswith("addr:")}
            if self.lobby_peer_id in counted and len(counted) >= len(ids):
                # roster is sorted by lobby_peer_id
                for i, peer in enumerate(self.roster, start=1):        
                    # manifest peer_id 1..k (7.4)  
                    peer.peer_id = i                                      
                self.manifest = list(self.roster)
                self.closed.set()

    # roster
    def _ids(self):
        return [p.lobby_peer_id for p in self.roster]                    

    def roster_size(self):
        with self.roster_lock:
            return len(self.roster)

    def cull_inactive(self):
        # Prune entries not refreshed within T_LOBBY_STALE (7.3); called from the main loop  
        if self.closed.is_set():
            return
        with self.roster_lock:
            gone = [p for p in self.roster if p.check_lifetime(self.stale)]
            for p in gone:
                self.roster.remove(p)
                print(f"Pruned stale peer {p.display_name}")
            if gone:
                self.reset_roster_timeout()

    def reset_roster_timeout(self):
        self.roster_timer = time.monotonic()

    def _print_roster(self, verb):
        print(f"{verb}: [ ", end="")
        for peer in self.roster:
            peer.print_name()
        print(f"] {len(self.roster)}/{self.max_players}")

    def add_roster(self, new_peer):
        with self.roster_lock:
            for peer in self.roster:
                if peer.lobby_peer_id == new_peer.lobby_peer_id:
                    peer.refresh_lifetime()
                    return False
            if len(self.roster) >= self.max_players:
                return False
            self.roster.append(new_peer)
            # RFC 7.4: ascending lobby_peer_id
            self.roster.sort(key=lambda p: p.lobby_peer_id)              
            self.reset_roster_timeout()
            self._print_roster("Adding")
            return True

    def remove_roster(self, lobby_peer_id):
        with self.roster_lock:
            if lobby_peer_id == self.lobby_peer_id:
                return False
            for peer in self.roster:
                if peer.lobby_peer_id == lobby_peer_id:
                    self.roster.remove(peer)
                    self.reset_roster_timeout()
                    self._print_roster("Removing")
                    return True
            return False