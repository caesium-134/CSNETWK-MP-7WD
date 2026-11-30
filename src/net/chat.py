import queue
import threading

DIRECT_MESSAGE, GROUP_MESSAGE = 0x18, 0x19

answers = queue.Queue()

def ask(prompt):
    print(prompt, end="", flush=True)
    line = answers.get()
    if line is None:
        raise EOFError
    return line


class ChatManager:
    def __init__(self, net, my_id, seat_of, manual=False):
        self.net = net
        self.my_id = my_id
        self.seat_of = seat_of
        self.manual = manual
        self.enabled = False
        self.started = False

    def start(self):
        self.enabled = True
        if self.started:
            return
        self.started = True
        threading.Thread(target=self._reader, daemon=True).start()

    def stop(self):
        self.enabled = False

    def handle(self, sender, typ, payload):
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str):
            return
        text = "".join(c for c in text if c.isprintable())[:500]
        seat = self.seat_of().get(sender)
        who = f"seat {seat}" if seat is not None else f"peer {sender}"
        tag = "DM" if typ == DIRECT_MESSAGE else "GM"
        print(f"[chat {tag}] {who}: {text}")

    def send_dm(self, seat, text):
        pid = self.net.seat_to_peer.get(seat)
        if pid is None or pid == self.my_id or pid not in self.net.channels:
            print(f"\n [chat] no player at seat {seat} \n")
            return False
        self.net.send(seat, DIRECT_MESSAGE, {"text": text})
        print(f"\n [chat -> seat {seat}] {text} \n")
        return True

    def send_gm(self, text):
        self.net.broadcast(GROUP_MESSAGE, {"text": text})
        print(f"\n [chat -> all] {text} \n")
        return True

    def command(self, line):
        if not self.enabled:
            print("[chat] not available until the game has started")
            return
        cmd, _, rest = line.strip().partition(" ")
        rest = rest.strip()
        if cmd == "/all" and rest:
            self.send_gm(rest)
            return
        if cmd == "/dm":
            seat_text, _, text = rest.partition(" ")
            text = text.strip()
            if seat_text.isdigit() and text:
                self.send_dm(int(seat_text), text)
                return
        print("[chat] usage: /dm <seat> <text>  or  /all <text>")

    def _reader(self):
        while True:
            try:
                line = input()
            except EOFError:
                answers.put(None)
                return
            if line.startswith("/"):
                self.command(line)
            elif self.manual and line.strip():
                answers.put(line)