
# magoo
# udp packet record (sec. 5)

import hashlib # for sha-256
from dataclasses import dataclass, asdict
from protocol.payload.payload import *

# to do think how to split ze hand_pass (handle multiple packets)

def gen_session_id(code: str) -> bytes:
    '''Takes a code string and convert into hashed SHA256(room_code)[0:16] 128 bit.'''
    h = hashlib.new("SHA256")
    h.update(code.encode())
    return h.digest()[:16]

def compare_session_id(user_code:str, received_code:str) -> bool:
    '''Takes both input and receiving hashed codes and return true if same, false if diff'''
    return gen_session_id(user_code) == received_code

def gen_participant_hash(lobby_peer_ids : list):
    string = " ".join(map(str, lobby_peer_ids))
    h = hashlib.new("SHA256")
    h.update(string.encode())
    return h.hexdigest()

def compare_participant_hash(user_list: list, received_hash:str) -> bool:
    return gen_participant_hash(user_list) == received_hash

@dataclass
class Packet():
    #L1
    ver:  int # 1
    type: int # 0x01 - 0x19 (from payload)
    flags: int # bit 0 = ACK, bit 1 = RT, bit 2-7 RESERVED = 00000
    reserved: int # 0

    #L2
    session_id: bytes # 128 BIT

    #L3
    sender_peer_id: int # 0xFFFF init
    payload_length: int

    #L4-L6
    seq_num: int # starts 1, monotonically inc
    ack_num: int # ack bytee
    payload: Payload 

def serialize_packet(packet: Packet) -> bytes:
    '''Serializes packet object into bytes for sending'''
    body = asdict(packet.payload)
    if packet.flags & 1 and not body:
        payload_bytes = b""
    else:
        payload_bytes = convert_to_json(body).encode("utf-8")
    packet.payload_length = len(payload_bytes)

    header =  packet.ver.to_bytes(1, 'big')
    header += packet.type.to_bytes(1, 'big')
    header += packet.flags.to_bytes(1, 'big')
    header += packet.reserved.to_bytes(1, 'big')

    header += packet.session_id

    header += packet.sender_peer_id.to_bytes(2, 'big')
    header += packet.payload_length.to_bytes(2, 'big')

    header += packet.seq_num.to_bytes(4, 'big')
    header += packet.ack_num.to_bytes(4, 'big')
    
    return bytes(header) + payload_bytes

# serialize/deserialize a packet
def deserialize_packet(recv_message: bytes) -> Packet:
    '''Deserializes bytes received to reconstruct a packet object'''

    if len(recv_message) < 32 or recv_message[0] != 1 or not 1 <= recv_message[1] <= 0x19:
        raise ValueError("bad header")
    if 32 + int.from_bytes(recv_message[22:24], "big") > len(recv_message):
        raise ValueError("bad length")

    ver = recv_message[0]
    msg_type = recv_message[1]
    flags = recv_message[2]
    reserved = recv_message[3]

    session_id = recv_message[4:20]
    sender_peer_id = int.from_bytes(recv_message[20:22], "big")
    payload_length = int.from_bytes(recv_message[22:24], "big")
    seq_num = int.from_bytes(recv_message[24:28], "big")
    ack_num = int.from_bytes(recv_message[28:32], "big")

    payload_bytes = recv_message[32:32 + payload_length]
    if payload_length:
        payload_dict = convert_from_json(payload_bytes.decode("utf-8"))  
    else:
        payload_dict = {}

    payload_obj = payload_dict

    return Packet(
        ver=ver,
        type=msg_type,
        flags=flags,
        reserved=reserved,
        session_id=session_id,
        sender_peer_id=sender_peer_id,
        payload_length=payload_length,
        seq_num=seq_num,
        ack_num=ack_num,
        payload=payload_obj,
    )