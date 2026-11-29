# mago
import collections
import dataclasses
import json
import threading
import time


from protocol.packet import Packet

from protocol.payload.payload import Payload
from protocol.timings import RTO_INIT, RTO_MAX, RETRY_MAX
from protocol.payload.payloadtypes import _TYPE_NAMES
from protocol.verbose import is_verbose, _write

FLAG_ACK = 1 << 0
FLAG_RT = 1 << 1
REORDER_BUF_MAX = 256
#  RFC 6.1: max unacknowledged messages in flight per channel
SEND_WINDOW = 4
HEADER_LEN = 32
# RFC 5: max size of a datagram
MAX_DATAGRAM = 1200        

def _type_int(t):
    return int(getattr(t, "value", t))

def trace(direction: str, pkt, addr=None):
    if not is_verbose():
        return
    flags = pkt.flags or 0
    typ = _type_int(pkt.type)
    name = _TYPE_NAMES.get(typ, hex(typ))
    where = f"peer {pkt.sender_peer_id}" if direction == "RX" else f"{addr}"
    arrow = "<-" if direction == "RX" else "->"
    if flags & FLAG_ACK:
        _write(f"[{direction}] {arrow} {where}  ACK of {name} ack_num={pkt.ack_num}")
        return
    body = pkt.payload
    if dataclasses.is_dataclass(body):
        body = dataclasses.asdict(body)
    rt = " [RETRANSMIT]" if flags & FLAG_RT else ""
    _write(f"[{direction}] {arrow} {where}  {name} seq={pkt.seq_num}{rt} {body}")

def _tx(host, addr, pkt):
    trace("TX", pkt, addr)
    host.send_message(addr, pkt, host.game_socket)

@dataclasses.dataclass
class _AckPayload(Payload):
    pass

def _to_payload_obj(payload):
    if isinstance(payload, Payload):
        return payload
    if isinstance(payload, dict):
        fields = [(k, object) for k in payload]
        return dataclasses.make_dataclass("_DictPayload", fields, bases=(Payload,))(**payload)
    return _AckPayload()

# RFC 5: messages over MAX_DATAGRAM must be split; nothing we send is that large, so only warn
def _warn_if_too_big(typ, payload):
    try:
        body = payload if isinstance(payload, dict) else dataclasses.asdict(payload)
        size = HEADER_LEN + len(json.dumps(body, separators=(",", ":")).encode("utf-8"))
    except Exception:
        return
    if size > MAX_DATAGRAM:
        print(f"[channel] WARNING: type 0x{_type_int(typ):02X} is {size} bytes, over the {MAX_DATAGRAM}-byte limit")


class PeerChannel:
    def __init__(self, peer_id: int, addr, base_rto: float = RTO_INIT):
        self.peer_id = peer_id
        self.addr = addr
        self.lock = threading.Lock()

        # Outgoing ARQ
        self.next_seq = 1
        self.backlog = collections.deque()
        self.unacked = {}                    # seq -> {"packet", "sent_at", "rto", "retries"}
        self.srtt = None
        self.rttvar = None
        self.base_rto = max(0.05, min(float(base_rto), RTO_MAX))
        self.rto = self.base_rto
        self.timeouts = 0
        self.exhausted = False

        # Incoming ordering
        self.expected_seq = 1
        self.reorder_buf = {}

    def update_addr(self, addr):
        with self.lock:
            self.addr = addr

    # ---- RTT / RTO ----
    def _rto_reset_value(self):
        if self.srtt is None:
            return self.base_rto
        return max(0.05, min(self.srtt + max(0.02, 4.0 * self.rttvar), RTO_MAX))

    def record_rtt(self, rtt_sec: float):
        if rtt_sec < 0:
            return
        with self.lock:
            if self.srtt is None:
                self.srtt = rtt_sec
                self.rttvar = rtt_sec / 2.0
            else:
                self.rttvar = 0.75 * self.rttvar + 0.25 * abs(self.srtt - rtt_sec)
                self.srtt = 0.875 * self.srtt + 0.125 * rtt_sec
            self.rto = self._rto_reset_value()

    # ---- sending ----
    def send_packet(self, host, session_id: bytes, my_id: int, typ: int, payload,
                    now: float = None, reliable: bool = True):
        if now is None:
            now = time.monotonic()
        _warn_if_too_big(typ, payload)
        body = _to_payload_obj(payload)
        with self.lock:
            addr = self.addr
            if addr is None:
                return
            # RFC 6.3: never resume on a failed channel
            if reliable and self.exhausted:       
                return
            seq = 0
            if reliable:
                seq = self.next_seq
                self.next_seq += 1
            pkt = Packet(ver=1, type=typ, flags=0, reserved=0, session_id=session_id,
                         sender_peer_id=my_id, payload_length=0, seq_num=seq, ack_num=0, payload=body)
            if reliable:
                self.backlog.append(pkt)
        if reliable:
            self._flush(host, now)
        else:
            _tx(host, addr, pkt)

    def _flush(self, host, now: float = None):
        if now is None:
            now = time.monotonic()
        out = []
        with self.lock:
            while self.backlog and len(self.unacked) < SEND_WINDOW and not self.exhausted:
                pkt = self.backlog.popleft()
                self.unacked[pkt.seq_num] = {"packet": pkt, "sent_at": now, "rto": self.rto, "retries": 0}
                out.append(pkt)
            addr = self.addr
        if addr is not None:
            for pkt in out:
                _tx(host, addr, pkt)

    def send_ack(self, host, session_id: bytes, my_id: int, ack_seq: int, acked_type):
        if ack_seq <= 0:
            return
        with self.lock:
            addr = self.addr
        if addr is None:
            return
        ack_pkt = Packet(ver=1, type=_type_int(acked_type), flags=FLAG_ACK, reserved=0,
                         session_id=session_id, sender_peer_id=my_id, payload_length=0,
                         seq_num=0, ack_num=ack_seq, payload=_AckPayload())
        _tx(host, addr, ack_pkt)

    def on_ack(self, host, ack_num: int, now: float = None):
        if now is None:
            now = time.monotonic()
        sample = None
        with self.lock:
            acked = [s for s in self.unacked if s <= ack_num]
            # duplicate ACK, nothing new
            if not acked:
                return                                    
            top = max(acked)
            for s in acked:
                ent = self.unacked.pop(s)
                if s == top and ent["retries"] == 0:      
                    sample = now - ent["sent_at"]
            # RFC 6.3: a successful ACK resets the RTO
            self.timeouts = 0                             
            self.rto = self._rto_reset_value()            
        if sample is not None:
            self.record_rtt(sample)
        self._flush(host, now)                            # the window has room again

    # ---- receiving ----
    def on_incoming(self, host, session_id: bytes, my_id: int, msg: Packet, now: float = None) -> list:
        if now is None:
            now = time.monotonic()
        flags = msg.flags or 0                    
        if flags & FLAG_ACK:                      
            self.on_ack(host, msg.ack_num or 0, now=now)
            return []

        if not isinstance(msg.payload, dict):
            return []

        seq = msg.seq_num or 0
        item = (msg.type, msg.sender_peer_id, msg.payload)

        # unreliable packet
        if seq <= 0:                              
            return [item]

        ready, send_ack = [], True
        with self.lock:
            # duplicate: re-ACK, never redeliver (RFC 6.4)
            if seq < self.expected_seq:
                pass                             
            elif seq == self.expected_seq:
                ready.append(item)
                self.expected_seq += 1
                while self.expected_seq in self.reorder_buf:
                    ready.append(self.reorder_buf.pop(self.expected_seq))
                    self.expected_seq += 1
            elif seq in self.reorder_buf:
                pass                              
            # duplicate of a buffered packet
            elif len(self.reorder_buf) < REORDER_BUF_MAX:
                self.reorder_buf[seq] = item
            # buffer full: stay silent, the sender retransmits
            else:
                send_ack = False                  
            cumulative = self.expected_seq - 1
        if send_ack:
            self.send_ack(host, session_id, my_id, cumulative, msg.type)
        return ready

    # ---- retransmission ----
    def tick_retransmit(self, host, now: float = None, retry_max: int = RETRY_MAX) -> bool:
        if now is None:
            now = time.monotonic()
        to_resend, exhausted_now = [], False

        with self.lock:
            if self.exhausted:
                return False
            addr = self.addr
            expired = sorted(s for s, e in self.unacked.items() if now - e["sent_at"] >= e["rto"])
            if expired:
                if self.timeouts >= retry_max:
                    self.unacked.clear()
                    self.backlog.clear()
                    self.exhausted = True
                    exhausted_now = True
                else:
                    self.timeouts += 1
                    self.rto = min(RTO_MAX, self.rto * 2)
                    for s in expired:
                        ent = self.unacked[s]
                        ent["retries"] += 1
                        ent["sent_at"] = now
                        ent["rto"] = min(RTO_MAX, ent["rto"] * 2)
                        pkt = ent["packet"]
                        pkt.flags = (pkt.flags or 0) | FLAG_RT
                        to_resend.append(pkt)

        if addr is not None:
            for pkt in to_resend:
                _tx(host, addr, pkt)
        if not exhausted_now:
            self._flush(host, now)
        return exhausted_now