# natt
# implementation of verbose mode 

import time

VERBOSE = False # verbose mode is off by default 
LOG_FILE = None

def set_verbose(value: bool, path=None):
    global VERBOSE, LOG_FILE
    VERBOSE = value 
    if path:
        LOG_FILE = open(path, "a", encoding="utf-8", buffering=1)

def is_verbose() -> bool:
    return VERBOSE 

# returns current local time as a string 
def _ts() -> str: 
    return time.strftime("%H:%M:%S")

def _write(line):
    if LOG_FILE is not None:
        LOG_FILE.write(line + "\n")
    else:
        print(line)

# e.g. [14:32:07] [John] SENT -> ('127.0.0.0', 5000): Hello 
def log_sent(peer_name, dest, message): 
    write_sent(peer_name, dest, message)
    return
    if VERBOSE: 
        print(f"[{_ts()}] [{peer_name}] SENT -> {dest}: {message}") 

def log_received(peer_name, source, message):
    write_received(peer_name, source, message)
    return
    if VERBOSE: 
        print(f"[{_ts()}] [{peer_name}] RECEIVED <- {source}: {message}")

def write_sent(peer_name, dest, message): 
    if VERBOSE: 
        _write(f"[{_ts()}] [{peer_name}] SENT -> {dest}: {message}") 

def write_received(peer_name, source, message):
    if VERBOSE: 
        _write(f"[{_ts()}] [{peer_name}] RECEIVED <- {source}: {message}")