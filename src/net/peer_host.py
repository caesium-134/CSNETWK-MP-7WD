import socket
import time
import threading
import sys 
from protocol import verbose
from sys import exit
from protocol.packet import *
from protocol.payload import *
from protocol.timings import *
from protocol.configs import * 

#to-do:
# implement udpee / mesh
# implement system to host mesh
#   every peer connects to everyone else
# implement directed/broadcast message
#   sending message/receiving
# implement fallback/
# make udp more stable/reliable

# get self
# get a peer id
# get all list of peers

class Peer_Host():
    def __init__(self, name):
        self.name = name
        self.channels = {}  
        self.lobby_socket = self.open_lobby()
        self.game_socket = self.open_game()

        self.peers = []

    def open_lobby(self):
        self.lobby_socket = self.init_socket(LOBBY_PORT)
        return self.lobby_socket

    def close_lobby(self):
        if self.lobby_socket:
            self.lobby_socket.close()

        # Reset to null
        self.lobby_socket = None

    def open_game(self):
        self.game_socket = self.init_socket(GAME_PORT)
        return self.game_socket

    def close_game(self):
        if self.game_socket:
            self.game_socket.close()

        # Reset to null
        self.game_socket = None
        
    def send_message(self, address, message, sock):
        '''Sends a message to other peers on a socket'''
        try:
            sock.sendto(serialize_packet(message), address)
            verbose.log_sent(self.name, address, message) # prints log if verbose mode is on
        except OSError:
            print("Error sending message")


    def receive_message(self, sock):
        '''Receives a message on a socket from another peer.
        (The parameter used to be called `socket`, which shadowed the socket module, so
        `except socket.timeout` raised AttributeError the first time it was reached.)'''
        if sock is None:
            return None, None
        try:
            message_bytes, addr = sock.recvfrom(4096)
            # deserialize_packet is called here, so the loop receives a Packet object
            message = deserialize_packet(message_bytes)
            verbose.log_received(self.name, addr, message)
            return message, addr
        except socket.timeout:
            return None, None # Normal behavior, allow the loop to check its stop-flag
        except (OSError, ValueError, IndexError) as e:  
            if sock.fileno() != -1:
                print(f"Error receiving/deserializing message: {e}")
            return None, None

    def init_socket(self, port):
        # Initialize a socket given a port 
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            if sys.platform == "win32":
                sock.ioctl(socket.SIO_UDP_CONNRESET, False) 
            sock.bind(("", port))
            return sock
        except OSError:
            print("Can't init socket")

    def host_to_peer(self):
        return (self.name, self.game_socket.getsockname()[0], self.game_socket.getsockname()[1])