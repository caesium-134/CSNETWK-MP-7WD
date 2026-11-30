# natt 
"""
Randomness ceremony and ring derivation (RFC 7.6)

start()                 broadcasts SEED_COMMIT {commitment = SHA256(n_P)}
handle_seed_commit()    handles commits.  When every live peer has committed:
                          broadcasts SEED_REVEAL {nonce}
handle_seed_reveal()    handles reveals, verified against the commit
                        when there is a mismatch, return ERROR COMMITMENT_MISMATCH and drop the peer 
                        when every live peer revealed: seed, ring, boards, guilds are
                        derived locally and RING_CONFIRM {seat, wonder_board, wonder_side}
                        is broadcast.
handle_ring_confirm()   handles confirms, compared with OUR derivation.
                        when there is a mismatch, return ERROR RING_MISMATCH and drop the peer 
tick()                  call every ~100 ms; enforces T_SEED_TIMEOUT on each of the three barriers
result                  None until the ceremony is DONE, then a returns ceremony result

NOTE (for README): 
- Hex nonces (n_P) are converted to raw bytes before hashing:   commitment = SHA256(bytes.fromhex(n_P)).hex()
- seed = SHA256(n_1 || ... || n_k) over the raw 32-byte nonces (n_P), ascending Sender Peer ID.
- Ring key  = SHA256(seed || peer_id as ONE byte), ascending.      Position = Seat.
- Board key = SHA256(seed || board_name utf-8), ascending, first k; side = low bit of the LAST byte of
  SHA256(seed || board_name || b"side") when sides are enabled (0 = A, 1 = B), otherwise always A.
- Guild key  = SHA256(seed || card_name utf-8), ascending, first k+2.
- PRNG (for the Age shuffles): HashPRNG below, stream block i = SHA256(seed || label || i as 8-byte big-endian), 
  Fisher-Yates from the end, unbiased rejection sampling.  
""" 

import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from protocol.timings import T_SEED_TIMEOUT

# message type bytes (RFC 8.1)
SEED_COMMIT, SEED_REVEAL, RING_CONFIRM, ERROR = 0x07, 0x08, 0x09, 0x14

DISCONNECTING_CODES = {"COMMITMENT_MISMATCH", "RING_MISMATCH"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()

# pure derivation functions (same on every peer, tested separately)
class HashPRNG:
    # Deterministic PRNG built on SHA-256  

    def __init__(self, seed: bytes, label: str):
        self._key = seed + label.encode("utf-8")
        self._counter = 0
        self._buf = b""

    def _bytes(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._buf += sha256(self._key + self._counter.to_bytes(8, "big"))
            self._counter += 1
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def randbelow(self, n: int) -> int:
        # uniform integer in [0, n) 
        if n <= 1:
            return 0
        bits = (n - 1).bit_length()
        nbytes = (bits + 7) // 8
        mask = (1 << bits) - 1

        # rejection sampling: no modulo bias
        while True:                                   
            r = int.from_bytes(self._bytes(nbytes), "big") & mask
            if r < n:
                return r

    def shuffle(self, items: list):
        for i in range(len(items) - 1, 0, -1):
            j = self.randbelow(i + 1)
            items[i], items[j] = items[j], items[i]

def derive_seed(n_P: dict) -> bytes:
    # n_P: {peer_id: 32 raw bytes} ; concatenated in ASCENDING peer id order  
    return sha256(b"".join(n_P[p] for p in sorted(n_P)))

def derive_ring(seed: bytes, peer_ids) -> list:
    # peer ids are in seat order (idx = seat) 
    return sorted(peer_ids, key=lambda p: sha256(seed + bytes([p])))

def derive_boards(seed: bytes, board_names, k: int, use_sides: bool = False) -> list:
    # [(board_name, side)] for seats 0..k-1 
    order = sorted(set(board_names), key=lambda n: (sha256(seed + n.encode("utf-8")), n))[:k]
    out = []
    for name in order:
        side = "A"
        if use_sides and sha256(seed + name.encode("utf-8") + b"side")[-1] & 1:
            side = "B"
        out.append((name, side))
    return out

def derive_guilds(seed: bytes, guild_names, k: int) -> list:
    # the k+2 guilds that go into the Age III deck 
    return sorted(set(guild_names), key=lambda n: (sha256(seed + n.encode("utf-8")), n))[:k + 2]

def age_rng(seed: bytes, age: int) -> HashPRNG:
    return HashPRNG(seed, f"age{age}")

@dataclass
class CeremonyResult:
    seed: bytes
    ring: list                    # ring[seat] = peer_id
    seat_of: dict                 # peer_id -> seat
    my_seat: int
    boards: list                  # boards[seat] = (name, side)
    guilds: list                  # k+2 guild names for Age III
    k: int

    def board_objects(self, wonders):
        # wonders = cards.load_wonders(); returns the list DraftPeer(boards=...) expects 
        return [wonders[b] for b in self.boards]

    def decks(self, db):
        # {age: shuffled deck of card names}; each peer gets same  deck; uses draft.build_age_deck 
        # cards are visited in sorted-name order 
        from draft import build_age_deck
        ordered = {n: db[n] for n in sorted(db)}
        return {age: build_age_deck(ordered, age, self.k, self.guilds if age == 3 else None,
                                    age_rng(self.seed, age)) for age in (1, 2, 3)}

# STATE MACHINE 
class SeedCeremony:
    COMMIT, REVEAL, CONFIRM, DONE, ABORTED = "COMMIT", "REVEAL", "CONFIRM", "DONE", "ABORTED"

    def __init__(self, network, my_id, peer_ids, wonders, db, use_sides=False, min_players=3,
                 on_drop=None, on_abort=None, clock=time.monotonic, timeout=T_SEED_TIMEOUT, n_P=None):
        """peer_ids: manifest peer ids of everybody in the session (including my_id).
        wonders: cards.load_wonders() output, db: cards.load_cards() output.
        on_drop(peer_id, reason): a peer was removed (timeout / failed reveal / bad RING_CONFIRM).
        on_abort(): fewer than min_players left."""
        self.network, self.my_id = network, my_id
        self.live = set(peer_ids)
        self.board_names = sorted({n for n, _ in wonders})
        self.guild_names = [n for n, c in db.items() if c.color == "Purple"]
        self.use_sides, self.min_players = use_sides, min_players
        self.on_drop, self.on_abort = on_drop or (lambda p, r: None), on_abort or (lambda: None)
        self.clock, self.timeout = clock, timeout
        self._nonce = n_P or os.urandom(32)
        self.phase = None                  
        self.commits, self.nonces, self.confirms = {}, {}, {}
        self.result = None
        self._deadline = 0.0
        self.log = []                     # (code, peer, detail) of every ERROR raised 

    # HELPERS  
    def _enter(self, phase):
        self.phase, self._deadline = phase, self.clock() + self.timeout

    def _error(self, code, peer, detail):
        self.log.append((code, peer, detail))
        print(f"[SEED ERROR] {code} about peer {peer}: {detail}")
        self.network.broadcast(ERROR, {"code": code, "offending_peer": peer, "detail": detail})
        if code in DISCONNECTING_CODES:
            self._drop(peer, "PROTOCOL_VIOLATION")

    def _drop(self, peer, reason):
        if peer == self.my_id or peer not in self.live:
            return
        self.live.discard(peer)
        self.commits.pop(peer, None)
        self.nonces.pop(peer, None)
        self.confirms.pop(peer, None)
        self.on_drop(peer, reason)
        if self.phase == self.ABORTED:
            return
        if len(self.live) < self.min_players:
            self.phase = self.ABORTED
            self.on_abort()                               # exactly once
            return
        self._advance()

    # COMMIT
    def start(self):
        self.commits[self.my_id] = sha256(self._nonce).hex()
        self._enter(self.COMMIT)
        self.network.broadcast(SEED_COMMIT, {"commitment": self.commits[self.my_id]})
        self._advance()

    def handle_seed_commit(self, sender, payload):
        if sender not in self.live or sender == self.my_id:
            return
        c = payload.get("commitment") if isinstance(payload, dict) else None
        if not (isinstance(c, str) and _HEX64.match(c)):
            self._error("MALFORMED_MESSAGE", sender, "SEED_COMMIT needs a 64-char lowercase hex commitment")
            return
        self.commits.setdefault(sender, c)       # first one wins; a duplicate is a harmless retransmit
        self._advance()

    # REVEAL eveal
    def handle_seed_reveal(self, sender, payload):
        if sender not in self.live or sender == self.my_id:
            return
        n = payload.get("nonce") if isinstance(payload, dict) else None
        if not (isinstance(n, str) and _HEX64.match(n)):
            self._error("MALFORMED_MESSAGE", sender, "SEED_REVEAL needs a 64-char lowercase hex nonce")
            return
        if sender not in self.commits:
            self._error("OUT_OF_PHASE", sender, "SEED_REVEAL before SEED_COMMIT")
            return
        if sha256(bytes.fromhex(n)).hex() != self.commits[sender]:
            self._error("COMMITMENT_MISMATCH", sender, "SHA256(nonce) does not match the SEED_COMMIT")
            return
        self.nonces.setdefault(sender, n)
        self._advance()

    # RING CONFIRM
    def handle_ring_confirm(self, sender, payload):
        if sender not in self.live or sender == self.my_id:
            return
        if not (isinstance(payload, dict) and isinstance(payload.get("seat"), int)
                and not isinstance(payload.get("seat"), bool)
                and isinstance(payload.get("wonder_board"), str) and payload.get("wonder_side") in ("A", "B")):
            self._error("MALFORMED_MESSAGE", sender, "RING_CONFIRM needs seat, wonder_board, wonder_side")
            return
        self.confirms.setdefault(sender, (payload["seat"], payload["wonder_board"], payload["wonder_side"]))
        self._advance()

    # DRIVER 
    def _advance(self):
        while True:
            if self.phase == self.COMMIT and self.live <= self.commits.keys():
                self._enter(self.REVEAL)
                self.nonces[self.my_id] = self._nonce.hex()
                self.network.broadcast(SEED_REVEAL, {"nonce": self._nonce.hex()})
                continue
            if self.phase == self.REVEAL and self.live <= self.nonces.keys():
                self._derive_and_confirm()
                continue
            if self.phase == self.CONFIRM:
                if self._check_confirms():
                    continue                              # someone was dropped, re-evaluate
                if self.live <= self.confirms.keys():
                    self.phase = self.DONE
                return
            return

    def _derive_and_confirm(self):
        seed = derive_seed({p: bytes.fromhex(self.nonces[p]) for p in self.live})
        ring = derive_ring(seed, self.live)
        k = len(ring)
        boards = derive_boards(seed, self.board_names, k, self.use_sides)
        self.result = CeremonyResult(seed, ring, {p: s for s, p in enumerate(ring)},
                                     ring.index(self.my_id), boards,
                                     derive_guilds(seed, self.guild_names, k), k)
        seat = self.result.my_seat
        self.confirms[self.my_id] = (seat, *boards[seat])
        self._enter(self.CONFIRM)
        self.network.broadcast(RING_CONFIRM, {"seat": seat, "wonder_board": boards[seat][0],
                                              "wonder_side": boards[seat][1]})

    def _check_confirms(self):
        """Compares every received RING_CONFIRM with our own derivation. True if a peer was dropped."""
        for peer, got in list(self.confirms.items()):
            if peer == self.my_id or peer not in self.result.seat_of:
                continue
            seat = self.result.seat_of[peer]
            expected = (seat, *self.result.boards[seat])
            if got != expected:
                self._error("RING_MISMATCH", peer, f"expected {expected}, got {got}")
                return True
        return False

    def tick(self, now=None):
        """Call every ~100 ms. A barrier that is still open after T_SEED_TIMEOUT drops its laggards (7.6)."""
        if self.phase not in (self.COMMIT, self.REVEAL, self.CONFIRM):
            return
        now = self.clock() if now is None else now
        if now < self._deadline:
            return
        have = {self.COMMIT: self.commits, self.REVEAL: self.nonces, self.CONFIRM: self.confirms}[self.phase]
        for peer in sorted(self.live - have.keys()):
            if self.phase == self.ABORTED:
                break
            print(f"[SEED] peer {peer} missed the {self.phase} barrier")
            self._drop(peer, "TIMEOUT")
        if self.phase in (self.COMMIT, self.REVEAL, self.CONFIRM):
            self._advance()
        if self.phase in (self.COMMIT, self.REVEAL, self.CONFIRM):
            self._deadline = now + self.timeout