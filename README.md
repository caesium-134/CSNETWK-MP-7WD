# CSNETWK MP 7WD 
## Run instructions 
### Verbose mode disabled; Autoplay mode  
```bash
    python main.py 
```
### Verbose mode enabled; Autoplay mode 
```bash
    python main.py --verbose
```
### Verbose mode disabled; Manual mode
```bash
    python main.py --manual
```
### Verbose mode enabled; Manual mode
```bash
    python main.py --verbose --manual
```

## Work Distribution Matrix 
### Table showing work distribution 
| Task / Feature | Member 1 (Mirai) | Member 2 (Natt) | Member 3 (Zed) | Member 4 (Nori) |
|---|---|---|---|---|
| UDP socket handling, message framing, and per-peer channel management |--------x--------| | | |
| Lobby Phase: presence gossip, roster convergence, session formation | |--------x-------| | |
| Randomness Ceremony & Ring/Wonder/Guild derivation (commit-reveal) | |--------x-------| | |
| Draft Turn engine (commit-reveal, hand pass, all Ages and turns) | | |--------x-------| | 
| Resource Trading logic | |--------x-------| | |
| Military Resolution & End-of-Game scoring consensus | | | |--------x-------|
| Peer disconnection consensus & error handling | | | |--------x-------|
| Message serialisation/deserialisation (all message types) |--------x--------| | | |
| Verbose mode (message logging, toggle on/off) |--------x--------| | | |
| Testing & interoperability | |--------x-------| | |
| README / documentation / AI disclosure | | |--------x-------| |  

## Deviations from RFC
1. The RFC writes SHA256(card_id || action || nonce) with no separator. We use plain string concatenation, nonce as 64 lowercase hex chars. (RFC 7.8 steps 1 and 3)
2. Everything in production, trade prices, affordability works only from PUBLIC info (tableaux) plus the buyer's own coins,
so every peer can compute the same answer (RFC 7.9). 
3. **RFC 7.6:**  
- Hex nonces (n_P) are converted to raw bytes before hashing: commitment = SHA256(bytes.fromhex(n_P)).hex()
- seed = SHA256(n_1 || ... || n_k) over the raw 32-byte nonces (n_P), ascending Sender Peer ID.
- Ring key  = SHA256(seed || peer_id as ONE byte), ascending. Position = Seat.
- Board key = SHA256(seed || board_name utf-8), ascending, first k; side = low bit of the LAST byte of SHA256(seed || board_name || b"side") when sides are enabled (0 = A, 1 = B), otherwise always A.
- Guild key  = SHA256(seed || card_name utf-8), ascending, first k+2.
- PRNG (for the Age shuffles): HashPRNG below, stream block i = SHA256(seed || label || i as 8-byte big-endian), Fisher-Yates from the end, unbiased rejection sampling.  
4. **Zero-cost BUILD (7.8 step 5):** besides chain builds, we also accept a zero cost_paid when the printed cost is "Free" (e.g. Lumber Yard) or when the builder paid fully from its own production. Otherwise legal builds get flagged.
5. **PROTOCOL_VIOLATION** is not in the ERROR code list (8.2), though 11.2 says to raise it. TODO: which code we send.
6. **cost_paid.coins** means coins paid to the bank for the card's printed coin cost. Neighbor purchases go in resources_bought.
7. **Commitment** is SHA256(card_id + action + nonce) as plain concatenation, nonce as 64 hex chars.

### Wonder abilities
- **Olympia A stage 2:** free build once per Age, announced as a BUILD with zero cost_paid.
- **Olympia B stage 3:** the neighbor guild is picked automatically (the one worth the most points), so all peers agree. A player cannot choose.
- **Babylon B stage 2:** the RFC says the leftover Turn 6 card is never announced. With this ability we send a second ACTION_ANNOUNCE (BUILD, zero cost, extra field "bonus": "LAST_CARD") on Turn 6. Other groups' clients may flag it.
- **Halikarnassus:** the RFC hides discards, so the player can only rebuild cards it discarded itself, not any peer's. Sent as a second ACTION_ANNOUNCE with "bonus": "HALIKARNASSUS".

## AI Usage
### AI declarations 
1. Claude (Anthropic) was used to plan the work split and generate first drafts of the draft engine (cards.py, draft.py, economy.py, stats.py, state.py, turn.py) and its tests. We reviewed and traced the code and ran simulate.py, test_state.py, test_abilities.py, and test_cheats.py.
2. Claude was used to plan and draft tests for seed.py, trading.py, and session.py. It was also used to find areas of improvement in the code. We reviewed and traced the code and ran test_seed.py, test_trading.py, and test_session.py. 
3. Claude was used to break down the RFC document into more manageable chunks for task delegation. 


## Limitations 

### Other
- Other peers' coin counts are not known exactly because wonder-stage purchases are private (RFC 12.2).
