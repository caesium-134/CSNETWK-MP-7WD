#magoo / natt

#peer class contain the peers in a lobby, including the user

import time
from protocol.timings import *

class LobbyPeer:
    def __init__(self, id, tuple):
        # 32 hex chars (RFC 8.2), generated locally at random
        self.lobby_peer_id = id          
        self.display_name = tuple[0]
        self.addr = tuple[1]
        self.port = tuple[2]

        # T_LOBBY_STALE_CNTR
        self.lifetime = time.monotonic()
        self.is_host = False              
        # manifest peer_id (1..k), assigned when the lobby closes (RFC 7.4)
        self.peer_id = None              

    def set_host(self, bool):
        self.is_host = bool

    def print_name(self):
        print(f"{self.display_name}", end=" ")

    def refresh_lifetime(self):
        self.lifetime = time.monotonic()

    # T LOBBY STALE
    def check_lifetime(self, stale=T_LOBBY_STALE):
        # true if this entry was not refreshed within `stale` seconds; own entry never goes stale 
        if self.is_host:
            return False
        return time.monotonic() - self.lifetime > stale