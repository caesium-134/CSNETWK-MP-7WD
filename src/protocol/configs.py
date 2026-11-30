import socket


def _get_local_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Does not need to send packets; picks the outbound interface IP
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except socket.gaierror:
            return "127.0.0.1"
    finally:
        sock.close()


HOST_ADDRESS = _get_local_ip()
BIND_ADDRESS = "0.0.0.0"

LOBBY_PORT = 7777
GAME_PORT = 0  # OS assigns an ephemeral port; read actual port via sock.getsockname()[1] after bind()

BUFFER_SIZE = 1200  # RFC Sec 5
MIN = 3
MAX = 7