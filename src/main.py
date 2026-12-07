# main entrypoint - magoo; game start-up - natt 
# python main.py [--v] [--name NAME] [--room CODE] [--lobby-timeout SECONDS] [--manual]
#   --v        verbose mode: print every message sent/received (REQUIRED for the demo)
#   --manual   pick your own card each turn  
#   no mode    defaults to autoplay, no human interaction 
import argparse
import os
import time
import sys

from net.chat import ask
 
HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(HERE, "draft")):
    if p not in sys.path:
        sys.path.insert(0, p)

from net.peer_host import Peer_Host
from net.lobby.lobby import Lobby
from protocol.verbose import set_verbose
from protocol.timings import T_LOBBY_TIMEOUT

def manual_chooser(peer, options):
    # Ask  which card + action to play. NOTE: other peers wait only T_TURN_TIMEOUT (8 s) for a commit; two misses in a row get the user disconnected (RFC 11.3) 
    print(f"\n--- Age {peer.age} turn {peer.turn} | coins {peer.me.coins} | "
          f"built {len(peer.me.built)} | wonder stages {peer.me.stages}/{len(peer.me.board.stages)} ---")
    print("Your hand :", ", ".join(peer.hand))
    print("You built :", ", ".join(peer.me.built) or "-")
    for i, (card, action, plan) in enumerate(options, 1):
        cost = "" if plan is None else f" (costs {plan['spend']} coins)"
        print(f"  {i:>2}. {action:<12} {card}{cost}")
    while True:
        try:
            n = int(ask("Choose a number: "))
            if 1 <= n <= len(options):
                print("Waiting for the other players...")
                return options[n - 1][0], options[n - 1][1]
        except ValueError:
            pass
        print("Not a valid choice.")


def main():
    parser = argparse.ArgumentParser(description="7WD - Seven Wonders Draft peer")
    parser.add_argument('--v', action='store_true', help="verbose mode: log every message")
    parser.add_argument('--name', help="display name (asked for if omitted)")
    parser.add_argument('--room', help="room code shared by all players (asked for if omitted)")
    parser.add_argument('--lobby-timeout', type=float, default=T_LOBBY_TIMEOUT,
                        help=f"seconds to look for players (default {T_LOBBY_TIMEOUT})")
    parser.add_argument('--manual', action='store_true', help="choose your own moves instead of random ones")
    parser.add_argument('--turn-timeout', type=float, default=None,
                        help="seconds to wait for each CARD_COMMIT (RFC T_TURN_TIMEOUT, default 8). "
                             "Give EVERY peer the same value, e.g. 60 when someone plays --manual.")
    args = parser.parse_args()

    set_verbose(args.v)

    print("Starting up 7WD.")
    name = args.name or input("Enter host name.\n").strip()
    room = args.room or input("Enter room code.\n").strip()

    if args.v:
        os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
        set_verbose(True, os.path.join(HERE, "logs", f"7wd_{name}_{time.strftime('%Y%m%d_%H%M%S')}.log"))
        print("Verbose log: " + os.path.join(HERE, "logs"))

    try:
        from cards import load_cards, load_wonders
        db, wonders = load_cards(), load_wonders()
    except ImportError as e:
        print(f"Missing Python package: {e}. Run:  python -m pip install openpyxl")
        return 1
    except FileNotFoundError as e:
        print(f"Card database not found: {e}\nPut Card_Database_7WD.xlsx next to draft/cards.py.")
        return 1

    import session as session_module
    from session import Session
    if args.turn_timeout:                                # RFC section 10: timers SHOULD be configurable
        import turn
        import protocol.timings as timings
        turn.T_TURN_TIMEOUT = session_module.T_TURN_TIMEOUT = timings.T_TURN_TIMEOUT = args.turn_timeout
        print(f"T_TURN_TIMEOUT set to {args.turn_timeout:g}s (all peers must use the same value)")
    if args.manual and not args.turn_timeout:
        print("Tip: other peers only wait 8 s for your move. Start everyone with --turn-timeout 60 for manual play.")
    peer_host = Peer_Host(name)
    lobby = Lobby(name, peer_host, timeout=args.lobby_timeout)
    print(f"Looking for 3-7 players with room code '{room}' on this network "
          f"(up to {args.lobby_timeout:.0f}s). Start the other instances now.")
    session = None
    try:
        session_id, peer_host, manifest = lobby.start(room)
        if session_id is None:
            print("Not enough players found (need at least 3 on the same room code). Try again.")
            return 1
        print("Players: " + ", ".join(f"{p.peer_id}={p.display_name}" for p in manifest))
        session = Session(name, peer_host, session_id, manifest, lobby.lobby_peer_id, db, wonders,
                          chooser=manual_chooser if args.manual else None)
        session.run()
    except KeyboardInterrupt:
        print("\nQuitting.")
        if session and session.disconnects:
            session.disconnects.quit_session()          # best-effort DISCONNECT(USER_QUIT)
    finally:
        peer_host.close_lobby()
        peer_host.close_game()
    return 0


if __name__ == "__main__":
    sys.exit(main())