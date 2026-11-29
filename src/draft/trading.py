import time

from protocol.timings import T_RESOURCE_TIMEOUT

RESOURCE_QUERY, RESOURCE_OFFER, RESOURCE_BUY = 0x0E, 0x0F, 0x10
RESOURCES = {"WOOD", "ORE", "CLAY", "STONE", "GLASS", "PAPYRUS", "TEXTILE"}
# original RESOURCE_QUERY + one re-send (RFC 7.9)
QUERY_ATTEMPTS = 2                      

def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)

class _Buy:
    # planned purchase - qty of one resource from one neighbor 
    def __init__(self, seat, buy):
        self.seat, self.resource, self.qty, self.coins = seat, buy["resource"], buy["qty"], buy["coins"]
        self.sent_at, self.attempts, self.offer = 0.0, 0, None

class TradeManager:
    def __init__(self, network, peer, disconnects=None, clock=time.monotonic, timeout=T_RESOURCE_TIMEOUT):
        self.network, self.peer, self.disconnects = network, peer, disconnects
        self.clock, self.timeout = clock, timeout
        # buyer state
        self.buys, self.result = [], None  
        # seller state = (buyer_seat, resource) -> (qty_available, price)      
        self.offered = {}     
        # (kind, seat, detail) for verbose / demo                   
        self.log = []                            

    # helpers
    def _error(self, code, seat, detail):
        self.log.append((code, seat, detail))
        print(f"[TRADE ERROR] {code} about Seat {seat}: {detail}")
        if self.disconnects is not None:
            self.disconnects.broadcast_error(code, seat, detail)

    def _is_neighbor(self, seat):
        return seat in (self.peer.left, self.peer.right) and seat != self.peer.seat

    # buyer
    def start(self, buys):
        # buys = DraftPeer.prepare_resolve() output; queries every seller at once. 
        now = self.clock()
        self.buys = [_Buy(seat, b) for seat, b in buys]
        self.result = None if self.buys else (True, None)
        for b in self.buys:
            self._send_query(b, now)

    def _send_query(self, b, now):
        b.attempts += 1
        b.sent_at = now
        self.network.send(b.seat, RESOURCE_QUERY, {"resource": b.resource, "qty": b.qty})

    def handle_offer(self, sender, payload):
        # RESOURCE_OFFER {resource, qty_available, price_per_unit} from a neighbor we queried 
        if not (isinstance(payload, dict) and payload.get("resource") in RESOURCES
                and _is_int(payload.get("qty_available")) and _is_int(payload.get("price_per_unit"))
                and payload["qty_available"] >= 0 and payload["price_per_unit"] >= 0):
            self._error("MALFORMED_MESSAGE", sender, "RESOURCE_OFFER needs resource, qty_available, price_per_unit")
            return
        for b in self.buys:
            if b.seat == sender and b.resource == payload["resource"] and b.offer is None and self.result is None:
                b.offer = (payload["qty_available"], payload["price_per_unit"])
                self._maybe_complete()
                return
         
    def _maybe_complete(self):
        if self.result is not None or any(b.offer is None for b in self.buys):
            return
        # validate against computation
        for b in self.buys:                                   
            avail, price = b.offer
            if avail < b.qty or price * b.qty != b.coins:
                detail = (f"Seat {b.seat} offered {avail}x {b.resource} at {price}, "
                          f"we planned {b.qty} at {b.coins // b.qty if b.qty else 0}")
                self.log.append(("OFFER_MISMATCH", b.seat, detail))
                print(f"[TRADE] {detail} -> falling back to DISCARD")
                self.result = (False, None)
                return
        for b in self.buys:                                   
            self.network.send(b.seat, RESOURCE_BUY, {"resource": b.resource, "qty": b.qty, "coins": b.coins})
        self.result = (True, None)

    def poll(self, now=None):
        # none while waiting; (ok, offender_seat), returned exactly once per start() 
        if self.result is None:
            now = self.clock() if now is None else now
            for b in self.buys:
                if b.offer is None and now - b.sent_at >= self.timeout:
                    # first silence: re-send once (7.9)
                    if b.attempts < QUERY_ATTEMPTS:           
                        self._send_query(b, now)
                    # second silence: neighbor is unresponsive
                    else:                                     
                        self.log.append(("TRADE_TIMEOUT", b.seat, b.resource))
                        self.result = (False, b.seat)
                        break
        if self.result is None:
            return None
        out, self.result = self.result, None
        self.buys = []
        return out

    tick = poll

    def finish(self, result):
        """Apply the outcome to the DraftPeer and return its ACTION_ANNOUNCE payload."""
        ok, offender = result
        if not ok:
            if offender is not None:
                # consensus hook + DISCARD
                self.peer.on_trade_timeout(offender)          
            else:
                card, _, _ = self.peer._pending
                # answered but unusable: plain DISCARD
                self.peer._pending = (card, "DISCARD", None)  
        return self.peer.commit_resolve()

    # seller
    def handle_query(self, sender, payload):
        # RESOURCE_QUERY {resource, qty}: MUST answer with an offer (RFC 7.9), even if qty_available is 0  
        if not (isinstance(payload, dict) and payload.get("resource") in RESOURCES and _is_int(payload.get("qty"))
                and payload["qty"] > 0):
            self._error("MALFORMED_MESSAGE", sender, "RESOURCE_QUERY needs a valid resource and qty > 0")
            return
        if not self._is_neighbor(sender):
            self._error("OUT_OF_PHASE", sender, "RESOURCE_QUERY from a seat that is not our neighbor")
            return
        offer = self.peer.offer_for(sender, payload["resource"])
        self.offered[(sender, payload["resource"])] = (offer["qty_available"], offer["price_per_unit"])
        self.network.send(sender, RESOURCE_OFFER, offer)

    def handle_buy(self, sender, payload):
        # RESOURCE_BUY {resource, qty, coins}: qty <= qty_available and coins == qty * price_per_unit, as offered 
        if not (isinstance(payload, dict) and payload.get("resource") in RESOURCES
                and _is_int(payload.get("qty")) and _is_int(payload.get("coins")) and payload["qty"] > 0):
            self._error("MALFORMED_MESSAGE", sender, "RESOURCE_BUY needs resource, qty, coins")
            return
        offered = self.offered.get((sender, payload["resource"]))
        if offered is None:
            self._error("OUT_OF_PHASE", sender, "RESOURCE_BUY without a RESOURCE_OFFER from us")
            return
        avail, price = offered
        if payload["qty"] > avail or payload["coins"] != payload["qty"] * price:
            self._error("MALFORMED_MESSAGE", sender,
                        f"RESOURCE_BUY {payload['qty']} for {payload['coins']} does not match offer {avail} at {price}")
            return
        # an offer pays out once
        del self.offered[(sender, payload["resource"])] 
        # credits the coins     
        self.peer.on_resource_buy(payload)                    
        self.log.append(("SOLD", sender, payload))

    def new_turn(self):
        # Call at the start of every Draft Turn: offers from the previous turn are void 
        self.offered.clear()