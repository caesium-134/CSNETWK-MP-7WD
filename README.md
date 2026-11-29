# CSNETWK MP 7WD 

## Build Instructions 
### Build and run instructions, including how to enable verbose mode 

Current run method: 
```bash
    python main.py 
```

## Work Distribution Matrix 
### Table showing work distribution (ref. docs)

## AI Usage
### AI declarations 
Zed: Claude (Anthropic) was used to plan the work split and generate first drafts of the draft engine (cards.py, draft.py, economy.py, stats.py, state.py, turn.py) and its tests. I reviewed and traced the code and ran simulate.py, test_state.py, test_abilities.py, and test_cheats.py.

## Limitations 

### Draft engine: deviations from the RFC
1. **Zero-cost BUILD (7.8 step 5):** besides chain builds, we also accept a zero cost_paid when the printed cost is "Free" (e.g. Lumber Yard) or when the builder paid fully from its own production. Otherwise legal builds get flagged.
2. **PROTOCOL_VIOLATION** is not in the ERROR code list (8.2), though 11.2 says to raise it. TODO: which code we send.
3. **cost_paid.coins** means coins paid to the bank for the card's printed coin cost. Neighbor purchases go in resources_bought.
4. **Commitment** is SHA256(card_id + action + nonce) as plain concatenation, nonce as 64 hex chars.

### Wonder abilities
- **Olympia A stage 2:** free build once per Age, announced as a BUILD with zero cost_paid.
- **Olympia B stage 3:** the neighbor guild is picked automatically (the one worth the most points), so all peers agree. A player cannot choose.
- **Babylon B stage 2:** the RFC says the leftover Turn 6 card is never announced. With this ability we send a second ACTION_ANNOUNCE (BUILD, zero cost, extra field "bonus": "LAST_CARD") on Turn 6. Other groups' clients may flag it.
- **Halikarnassus:** the RFC hides discards, so the player can only rebuild cards it discarded itself, not any peer's. Sent as a second ACTION_ANNOUNCE with "bonus": "HALIKARNASSUS".

### Other
- Other peers' coin counts are not known exactly because wonder-stage purchases are private (RFC 12.2).
