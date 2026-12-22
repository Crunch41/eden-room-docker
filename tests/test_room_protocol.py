#!/usr/bin/env python3
"""Exercise a real room server over the ENet room protocol with generated clients.

  python3 tests/test_room_protocol.py --image IMAGE    run the image, as CI does
  python3 tests/test_room_protocol.py --binary PATH    run a locally built eden-room
  python3 tests/test_room_protocol.py --binary PATH --stress SECONDS
                                                       the live relay settings under churn

The clients need the ENet shared library (libenet7 on Debian and Ubuntu). No game or
account is involved. The checks follow the patches: admission and rejection, join rate
limiting, a member that joins twice, local moderator rights, packet validation, relay (byte
for byte, including to unknown addresses, and the delivery each kind of packet gets), the
console log labels, short checks (counted, not logged one by one), the sessions file, DIAG
(including what it sees of a member whose packets to the room are delayed, lost and paused),
the ping of a session (also with DIAG off), who is in the room now, bans and the ban list, the
other relay modes and limits, connections that never join, the one line --version prints, and a
clean SIGTERM stop.

Public rooms use a stand-in lobby, which the image reaches through host.docker.internal. The
room is stopped while it registers or unregisters, also with a lobby that is slow to answer,
and must save its ban list first and log no error (the stand-in answers the DELETE like the
real lobby). Its updates must list players in the lobby's format, it must keep trying when the
first registration fails, and it must register again when the lobby has dropped it (404) or
leaves an update unanswered.

With --binary, a room whose log can't be written is stopped too. --stress runs unsequenced
relay with fragmenting packets while members join, leave, vanish and time out, then stops the
room under load; build the room with a sanitizer to use it.
"""

import argparse
import ctypes as C
import ctypes.util
import io
import json
import os
import re
import resource
import select
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

PASSWORD = "generated-only"
MODERATOR = "generated-second"
ROOM_ENV = {
    "EDEN_ROOM_RELAY_MODE": "unsequenced",  # as the image sets
    "EDEN_ROOM_MOD_USERNAME": MODERATOR,
    "EDEN_ROOM_DIAG_INTERVAL_SEC": "1",
}

# RoomMessageTypes in src/network/room.h
JOIN_REQUEST, JOIN_SUCCESS, ROOM_INFORMATION, SET_GAME_INFO, PROXY_PACKET = 1, 2, 3, 4, 5
LDN_PACKET, CHAT_MESSAGE, NAME_COLLISION, VERSION_MISMATCH, WRONG_PASSWORD = 6, 7, 8, 10, 11
ROOM_IS_FULL = 13
HOST_BANNED, MOD_KICK, MOD_BAN, MOD_UNBAN = 16, 17, 18, 19
MOD_PERMISSION_DENIED, JOIN_SUCCESS_AS_MOD = 22, 24
NETWORK_VERSION = 1
# ENetPacketFlag of a received packet: how the room sent it
RELIABLE, UNSEQUENCED, UNRELIABLE_FRAGMENT = 1, 2, 8
# Network::Protocol in src/common/socket_types.h
TCP, UDP = 3, 4


class Address(C.Structure):
    _fields_ = [("host", C.c_uint32), ("port", C.c_uint16)]


class Packet(C.Structure):
    _fields_ = [("references", C.c_size_t), ("flags", C.c_uint32),
                ("data", C.c_void_p), ("length", C.c_size_t)]


class Event(C.Structure):
    _fields_ = [("type", C.c_int), ("peer", C.c_void_p), ("channel", C.c_uint8),
                ("data", C.c_uint32), ("packet", C.POINTER(Packet))]


def load_enet():
    name = ctypes.util.find_library("enet")
    if not name:
        sys.exit("The ENet shared library is missing (apt install libenet7).")
    lib = C.CDLL(name)
    for function, args, result in [
        ("enet_initialize", [], C.c_int),
        ("enet_host_create", [C.c_void_p, C.c_size_t, C.c_size_t, C.c_uint32, C.c_uint32], C.c_void_p),
        ("enet_host_connect", [C.c_void_p, C.POINTER(Address), C.c_size_t, C.c_uint32], C.c_void_p),
        ("enet_host_service", [C.c_void_p, C.POINTER(Event), C.c_uint32], C.c_int),
        ("enet_host_flush", [C.c_void_p], None),
        ("enet_host_destroy", [C.c_void_p], None),
        ("enet_address_set_host_ip", [C.POINTER(Address), C.c_char_p], C.c_int),
        ("enet_packet_create", [C.c_void_p, C.c_size_t, C.c_uint32], C.POINTER(Packet)),
        ("enet_packet_destroy", [C.POINTER(Packet)], None),
        ("enet_peer_send", [C.c_void_p, C.c_uint8, C.POINTER(Packet)], C.c_int),
        ("enet_peer_disconnect", [C.c_void_p, C.c_uint32], None),
        ("enet_peer_reset", [C.c_void_p], None),
    ]:
        getattr(lib, function).argtypes = args
        getattr(lib, function).restype = result
    assert lib.enet_initialize() == 0
    return lib


def string(value):
    value = value.encode()
    return struct.pack("!I", len(value)) + value


def ldn(remote, broadcast, payload):
    """An LDN packet: type, LAN packet type, local IP, remote IP, broadcast flag, payload."""
    return bytes([LDN_PACKET, 0, 10, 0, 0, 1]) + bytes(remote) + bytes([broadcast]) + payload


def proxy(remote, protocol, broadcast, payload, local=b"\x0a\0\0\x01"):
    """A proxy packet: type; domain, IP and port of both ends; protocol; broadcast flag; payload."""
    return (bytes([PROXY_PACKET, 0]) + bytes(local) + b"\x30\x39" + b"\0" + bytes(remote) + b"\x30\x39"
            + bytes([protocol, broadcast]) + payload)


class Client:
    def __init__(self, lib, address, source=None):
        self.lib = lib
        bind = None
        if source:  # a loopback source address of its own, for the per-address join rate limit
            bind = Address(port=0)
            assert lib.enet_address_set_host_ip(C.byref(bind), source.encode()) == 0
        self.host = lib.enet_host_create(C.byref(bind) if bind else None, 1, 1, 0, 0)
        assert self.host
        self.peer = lib.enet_host_connect(self.host, C.byref(address), 1, 0)
        assert self.peer
        self.messages = []
        self.flags = {}  # message -> the ENet flags it arrived with
        self.connected = self.disconnected = False

    def pump(self):
        event = Event()
        while self.lib.enet_host_service(self.host, C.byref(event), 0) > 0:
            if event.type == 1:
                self.connected = True
            elif event.type == 2:
                self.disconnected = True
            elif event.type == 3:
                packet = event.packet.contents
                message = C.string_at(packet.data, packet.length)
                self.messages.append(message)
                self.flags[message] = packet.flags
                self.lib.enet_packet_destroy(event.packet)

    def send(self, payload):
        packet = self.lib.enet_packet_create(payload, len(payload), 1)  # reliable
        assert self.lib.enet_peer_send(self.peer, 0, packet) == 0
        self.lib.enet_host_flush(self.host)

    def join(self, nickname, password=PASSWORD, version=NETWORK_VERSION):
        self.send(bytes([JOIN_REQUEST]) + string(nickname) + b"\xff" * 4 + struct.pack("!I", version)
                  + string(password) + string(""))

    def has(self, message_id, content=b""):
        return any(m and m[0] == message_id and content in m for m in self.messages)


class Room:
    """The room under test: start(), address, output(), stop() -> clean exit."""

    def __init__(self, args, temp, env=ROOM_ENV, max_members=2, extra_args=(), preexec_fn=None,
                 ban_list="YuzuRoom-BanList-1\n\n", lobby=None):
        self.args = args
        self.temp = Path(temp)
        self.env = env
        self.max_members = max_members
        self.extra_args = list(extra_args)
        self.preexec_fn = preexec_fn
        self.ban_list_text = ban_list
        self.lobby = lobby  # (username, Lobby) for a public room
        self.name = "eden-protocol-" + uuid.uuid4().hex[:12]
        self.process = None

    def start(self):
        if self.args.image:
            env = [f"--env={key}={value}" for key, value in self.env.items()]
            if self.lobby:
                username, lobby = self.lobby
                # Eden no longer has lobby tokens, but existing setups still set TOKEN: the image
                # must ignore it and announce anyway.
                env += [f"--env=USERNAME={username}", "--env=TOKEN=generated-legacy-token",
                        f"--env=WEB_API_URL={lobby.container_url}", "--add-host=host.docker.internal:host-gateway"]
            subprocess.run(["docker", "run", "-d", "--name", self.name, "--cpus", "1", "--memory", "512m",
                            f"--env=PASSWORD={PASSWORD}", f"--env=MAX_MEMBERS={self.max_members}",
                            "--env=ROOM_NAME=Generated acceptance", *env, self.args.image],
                           check=True, stdout=subprocess.DEVNULL, timeout=60)
            networks = self.inspect()["NetworkSettings"]["Networks"]
            return next(iter(networks.values()))["IPAddress"], 24872
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        ban_list = self.ban_list = self.temp / "ban_list.txt"
        ban_list.write_text(self.ban_list_text)
        if self.lobby:
            username, lobby = self.lobby
            self.extra_args += [f"--username={username}", "--web-api-url", lobby.url]
        self.log = open(self.temp / "room.log", "wb")
        self.process = subprocess.Popen(
            [self.args.binary, "--room-name", "Generated acceptance", "--port", str(port),
             "--max-members", str(self.max_members), "--bind-address", "127.0.0.1", "--password", PASSWORD,
             "--preferred-game", "Any Game", "--preferred-game-id", "0", "--ban-list-file", str(ban_list),
             *self.extra_args],
            env={**os.environ, "EDEN_ROOM_SESSIONS_FILE": str(self.temp / "sessions.jsonl"),
                 "EDEN_ROOM_NOW_FILE": str(self.temp / "now.json"), "EDEN_ROOM_BAN_LIST_FILE": str(ban_list),
                 **self.env, "HOME": str(self.temp)},
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT, preexec_fn=self.preexec_fn)
        return "127.0.0.1", port

    def inspect(self):
        return json.loads(subprocess.check_output(["docker", "inspect", self.name], timeout=30))[0]

    def output(self, colour=False):
        """The room's log; docker logs without its colour codes unless colour is set."""
        if self.args.image:
            text = subprocess.run(["docker", "logs", self.name], capture_output=True, timeout=30).stdout.decode()
            return text if colour else re.sub(r"\x1b\[[0-9;]*m", "", text)
        return (self.temp / "room.log").read_bytes().decode(errors="replace")

    def stop(self):
        """Stop with SIGTERM; True when the room shut down by itself within 10 seconds, with exit
        code 0."""
        if self.args.image:
            subprocess.run(["docker", "stop", "--time", "10", self.name], check=True,
                           stdout=subprocess.DEVNULL, timeout=60)
            return self.inspect()["State"]["ExitCode"] == 0
        self.process.send_signal(signal.SIGTERM)
        try:
            return self.process.wait(timeout=10) == 0
        except subprocess.TimeoutExpired:
            return False

    IMAGE_BAN_LIST = "/home/eden/.local/share/eden-room/ban_list.txt"
    IMAGE_SESSIONS = "/home/eden/.local/share/eden-room/sessions.jsonl"
    IMAGE_NOW = "/tmp/eden-room-now.json"

    def read(self, name, image_path):
        """A file the room writes, or None if there is none."""
        if self.args.image:  # docker cp writes a tar, and also reads a stopped container
            copied = subprocess.run(["docker", "cp", f"{self.name}:{image_path}", "-"],
                                    capture_output=True, timeout=30)
            if copied.returncode != 0:
                return None
            with tarfile.open(fileobj=io.BytesIO(copied.stdout)) as tar:
                return tar.extractfile(tar.getmembers()[0]).read().decode()
        path = self.temp / name
        return path.read_text(encoding="utf-8") if path.exists() else None

    def records(self):
        """The sessions file's lines (one JSON object each), or [] if there is no file."""
        text = self.read("sessions.jsonl", self.IMAGE_SESSIONS) or ""
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def now(self):
        """Who is in the room, {player: game}, or None if there is no file."""
        text = self.read("now.json", self.IMAGE_NOW)
        return None if text is None else {p["name"]: p["game"] for p in json.loads(text)["players"]}

    def bans(self):
        """The nicknames and addresses in the ban list, as Eden reads it: a line that names the
        format, the nicknames, an empty line, the addresses."""
        magic, *lines = self.read("ban_list.txt", self.IMAGE_BAN_LIST).splitlines()
        assert magic == "YuzuRoom-BanList-1", magic
        gap = lines.index("")
        return lines[:gap], lines[gap + 1:]

    def sessions(self):
        """The sessions file without the lines that note that the room is on."""
        return [record for record in self.records() if "name" in record]

    def remove_ban_list(self):
        if self.args.image:
            subprocess.run(["docker", "exec", self.name, "rm", "-f", self.IMAGE_BAN_LIST], check=True, timeout=30)
        else:
            self.ban_list.unlink()

    def has_ban_list(self):
        if self.args.image:  # docker cp also reads a stopped container
            return subprocess.run(["docker", "cp", f"{self.name}:{self.IMAGE_BAN_LIST}", "-"],
                                  capture_output=True, timeout=30).returncode == 0
        return self.ban_list.exists()

    def running(self):
        if self.args.image:
            return self.inspect()["State"]["Running"]
        return self.process.poll() is None

    def remove(self):
        if self.args.image:
            subprocess.run(["docker", "rm", "-fv", self.name], capture_output=True, timeout=30)
        elif self.process:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            self.log.close()


def run(args, temp):
    room = Room(args, temp)
    clients = []
    results = []
    try:
        ip, port = room.start()
        lib = load_enet()
        address = Address(port=port)
        assert lib.enet_address_set_host_ip(C.byref(address), ip.encode()) == 0

        def wait(predicate, seconds=5):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                for client in clients:
                    client.pump()
                if predicate():
                    return True
                time.sleep(0.01)
            return False

        def check(name, ok):
            if not ok:
                print(room.output()[-6000:], file=sys.stderr)
                raise AssertionError(name)
            results.append(name)

        def connect():
            client = Client(lib, address)
            clients.append(client)
            assert wait(lambda: client.connected, 10), "ENet connection failed"
            return client

        def next_join_allowed():
            time.sleep(1.1)  # one join attempt per address per second

        time.sleep(2)
        bad = connect()
        bad.join("wrong-password", password="wrong")
        check("wrong password rejected, peer released", wait(lambda: bad.has(WRONG_PASSWORD) and bad.disconnected))
        next_join_allowed()
        old = connect()
        old.join("wrong-version", version=NETWORK_VERSION + 98)
        check("version mismatch rejected, peer released", wait(lambda: old.has(VERSION_MISMATCH) and old.disconnected))
        next_join_allowed()
        # A tool that looks whether the room is up: joins, says it runs no game and leaves.
        visitor = connect()
        visitor.join("generated-visitor")
        check("visitor admitted", wait(lambda: visitor.has(JOIN_SUCCESS)))
        visitor.send(bytes([SET_GAME_INFO]) + string("") + struct.pack("!Q", 0) + string(""))
        lib.enet_peer_disconnect(visitor.peer, 0)
        lib.enet_host_flush(visitor.host)
        check("visitor leaves at once", wait(lambda: visitor.disconnected))
        next_join_allowed()

        first = connect()
        first.join("generated-first")
        check("member admitted", wait(lambda: first.has(JOIN_SUCCESS)))
        hasty = connect()
        hasty.join("generated-hasty")
        check("second join within a second refused",
              wait(lambda: hasty.disconnected) and not hasty.has(JOIN_SUCCESS))
        next_join_allowed()
        first.join("generated-ghost")  # would stay on the member list after first left
        check("a member can't join a second time on its connection",
              not wait(lambda: first.has(ROOM_INFORMATION, b"generated-ghost"), 1.1))
        second = connect()
        second.join(MODERATOR)
        check("EDEN_ROOM_MOD_USERNAME on a local address is moderator", wait(lambda: second.has(JOIN_SUCCESS_AS_MOD)))
        first.send(bytes([MOD_KICK]) + string(MODERATOR))
        check("kick from a non-moderator denied", wait(lambda: first.has(MOD_PERMISSION_DENIED)))

        first.send(bytes([CHAT_MESSAGE]) + string("generated-chat"))
        check("chat relayed", wait(lambda: second.has(CHAT_MESSAGE, b"generated-chat")))
        first.send(bytes([SET_GAME_INFO]) + string("Generated game") + struct.pack("!Q", 1) + string("fixture"))
        check("game info broadcast", wait(lambda: second.has(ROOM_INFORMATION, b"Generated game")))

        relay = ldn(b"\xff" * 4, 1, struct.pack("!I", 16) + b"generated-relay!")
        first.send(relay)
        check("LDN broadcast relayed byte for byte", wait(lambda: relay in second.messages))
        check("LDN packets relayed reliably", second.flags[relay] == RELIABLE)
        for name, packet, flags in [
            ("UDP proxy packet relayed unsequenced", proxy(b"\xff" * 4, UDP, 1, b"generated-game"), UNSEQUENCED),
            ("large UDP proxy packet relayed as unreliable fragments",
             proxy(b"\xff" * 4, UDP, 1, os.urandom(1400)), UNRELIABLE_FRAGMENT),
            ("TCP proxy packet relayed reliably", proxy(b"\xff" * 4, TCP, 1, b"generated-stream"), RELIABLE),
        ]:
            first.send(packet)
            check(name, wait(lambda: packet in second.messages) and second.flags[packet] == flags)
        unknown = ldn(b"\x01\x02\x03\x04", 0, b"generated-unknown-address")
        first.send(unknown)
        check("LDN packet to an unknown address broadcast", wait(lambda: unknown in second.messages))

        second.messages.clear()
        outsider = connect()
        outsider.send(relay)
        check("peer that never joined cannot relay", not wait(lambda: second.has(LDN_PACKET), 1))
        for bad_packet in (bytes([LDN_PACKET]), relay[:8], relay + b"x" * 1600, bytes([CHAT_MESSAGE, 0, 0])):
            first.send(bad_packet)
        check("truncated and oversized packets not relayed", not wait(lambda: second.has(LDN_PACKET), 1))
        first.send(relay)
        check("relay still works after bad packets", wait(lambda: relay in second.messages))

        lib.enet_peer_disconnect(first.peer, 0)
        lib.enet_host_flush(first.host)
        check("graceful disconnect", wait(lambda: first.disconnected))
        next_join_allowed()
        rejoined = connect()
        rejoined.join("generated-first")
        check("nickname and slot reusable after disconnect", wait(lambda: rejoined.has(JOIN_SUCCESS)))
        time.sleep(1.5)  # one DIAG report
        second.send(bytes([MOD_KICK]) + string("generated-first"))
        check("moderator kick", wait(lambda: rejoined.disconnected))
        if args.image:  # the stats page: the page and the sessions file, nothing else from the volume
            def http_get(path):
                try:
                    with urllib.request.urlopen(f"http://{ip}:8080{path}", timeout=5) as response:
                        return response.status, response.read().decode(errors="replace")
                except urllib.error.HTTPError as error:
                    return error.code, ""
                except OSError:
                    return None, ""
            check("stats page served", "<title>Eden room stats</title>" in http_get("/")[1])
            check("stats page serves the sessions file",
                  wait(lambda: '"name":"generated-first"' in http_get("/data/sessions.jsonl")[1]))
            check("stats page serves who is in the room now",
                  wait(lambda: f'"name":"{MODERATOR}"' in http_get("/data/now.json")[1]))
            check("stats page serves nothing else from the volume",
                  all(http_get(path)[0] == 404 for path in
                      ("/data/ban_list.txt", "/data/", "/ban_list.txt", "/data/../data/sessions.jsonl.bak")))

        # A member that has done nothing yet is logged too, after a few seconds.
        check("log shows JOIN of an idle member",
              wait(lambda: f"JOIN   {MODERATOR} joined  2/2 · " in room.output()))
        log = room.output()
        for label, text in [("JOIN with players, RTT and address", "JOIN   generated-first joined  1/2 · "),
                            ("LEAVE with session length", "LEAVE  generated-first left after "),
                            ("LEAVE of a member that never played", ", didn't play  1/2"),
                            ("KICK", "KICK   generated-first was kicked  1/2 · "),
                            ("CHAT", "CHAT   generated-first: generated-chat"),
                            ("GAME", "GAME   generated-first is playing Generated game (fixture)"),
                            ("STAT", "STAT   "), ("STAT uplink", " up_holds "),
                            ("DIAG boot", "DIAG   boot mode=unsequenced ldn=reliable"),
                            ("DIAG report", "DIAG   mode=unsequenced members="),
                            ("DIAG member", "DIAG   member ["), ("DIAG advice", "DIAG   advice: ")]:
            check(f"log shows {label}", text in log)
        holds = [int(n) for n in re.findall(r"DIAG   mode=.* up_holds=(\d+) ", log)]
        check("no holds on a clean path (a fragmented packet is not one)", holds and not any(holds))
        check("DIAG does not call the transport clean", "looks clean" not in log)
        check("no PING line (the RTT is on the JOIN line)", "PING " not in log)
        check("JOIN shows RTT and address",
              re.search(r"JOIN   generated-first joined  1/2 · \d+ms · \d+\.\d+\.\d+\.\d+", log) is not None)
        if args.image:
            check("docker logs colours the labels", "\x1b[32mJOIN " in room.output(colour=True))
            check("log says how to stop the room",
                  "Room is open. Stop the process to close it cleanly." in log and "Q+Enter" not in log)
        check("SIGTERM stops the room cleanly", room.stop())

        log = room.output()
        check("a visit under 3 seconds without a game is not logged", "generated-visitor" not in log)
        check("a refused second join is not logged", "generated-ghost" not in log)
        check("a kind of bad packet is logged once a minute at most",
              log.count("Dropping malformed LDN packet") == 1 and log.count("Dropping oversized LDN packet") == 1)
        check("log counts the short checks", re.search(
            r" 1 short check on \w{3} \d\d \w{3} \d{4} \(visits under 3 seconds without a game\)", log) is not None)
        notes = [record["on"] for record in room.records() if "on" in record]
        check("sessions file notes that the room is on",
              notes and all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", note) for note in notes))
        sessions = room.sessions()
        by_end = {(record["name"], record["ended"]): record for record in sessions}
        check("sessions file leaves out the short check",
              {record["name"] for record in sessions} == {"generated-first", MODERATOR})
        left = by_end.get(("generated-first", "left"), {})
        check("sessions file records a leave", bool(left))
        check("sessions file: times, length and RTT",
              re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", left.get("joined", "")) is not None
              and left.get("seconds", -1) >= 0 and left.get("ping_ms", -1) >= 0)
        check("sessions file: game time and packets",
              [(game["name"], game.get("id")) for game in left.get("games", [])] == [("Generated game", "0000000000000001")]
              and left.get("game_packets", 0) > 0 and left.get("played") is False)
        check("sessions file records a kick", ("generated-first", "kicked") in by_end)
        check("sessions file records members still in the room when it stops",
              (MODERATOR, "room stopped") in by_end)
        return results
    finally:
        for client in clients:
            client.lib.enet_host_destroy(client.host)
        room.remove()


class DelayLink:
    """A UDP hop between one client and the room, like a long uplink: what the client sends
    reaches the room `delay` seconds later, and with drop_next set, the next datagram that
    carries data (not just acknowledgements) is lost. What the room sends passes straight back."""

    def __init__(self, room_ip, room_port, delay):
        import collections
        import threading
        self.delay = delay
        self.drop_next = False
        self.dropped = 0
        self.client_side = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.client_side.bind(("127.0.0.1", 0))
        self.port = self.client_side.getsockname()[1]
        self.room_side = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.room_side.connect((room_ip, room_port))
        self.client = None
        self.queue = collections.deque()  # (due, datagram), in order
        self.running = True
        self.thread = threading.Thread(target=self.forward, daemon=True)
        self.thread.start()

    def forward(self):
        while self.running:
            timeout = max(0.0, self.queue[0][0] - time.monotonic()) if self.queue else 0.05
            readable, _, _ = select.select([self.client_side, self.room_side], [], [], min(timeout, 0.05))
            for sock in readable:
                if sock is self.client_side:
                    data, self.client = sock.recvfrom(65536)
                    if self.drop_next and len(data) > 150:
                        self.drop_next = False
                        self.dropped += 1
                    else:
                        self.queue.append((time.monotonic() + self.delay, data))
                else:
                    data = sock.recv(65536)
                    if self.client:
                        self.client_side.sendto(data, self.client)
            while self.queue and self.queue[0][0] <= time.monotonic():
                self.room_side.send(self.queue.popleft()[1])

    def close(self):
        self.running = False
        self.thread.join()
        self.client_side.close()
        self.room_side.close()


def uplink(args, temp):
    """What DIAG and STAT see of a member whose packets reach the room 30 ms late, when one of
    them is lost and when the member then stops sending for a while: the loss has to show as a
    hold on the member's stream, the pause as a gap no hold explains."""
    room = Room(args, temp)
    link = client = None
    results = []
    try:
        ip, port = room.start()
        lib = load_enet()
        time.sleep(2)
        link = DelayLink(ip, port, 0.03)
        address = Address(port=link.port)
        assert lib.enet_address_set_host_ip(C.byref(address), b"127.0.0.1") == 0
        client = Client(lib, address)

        def play(seconds, send=True):  # a game packet every frame
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                client.pump()
                if send:
                    client.send(proxy(b"\xff" * 4, UDP, 1, os.urandom(200)))
                time.sleep(1 / 60)

        def check(name, ok):
            if not ok:
                print(room.output()[-6000:], file=sys.stderr)
                raise AssertionError(name)
            results.append(name)

        end = time.monotonic() + 10
        while time.monotonic() < end and not client.connected:
            client.pump()
            time.sleep(0.01)
        client.join("generated-uplink")
        play(1, send=False)
        check("member joined over the delaying link", client.has(JOIN_SUCCESS))
        play(2)  # long enough for the client's RTT estimate to settle
        link.drop_next = True
        play(1)
        check("link lost one datagram", link.dropped == 1)
        play(0.4, send=False)
        play(1.5)  # and a DIAG report
        lib.enet_peer_disconnect(client.peer, 0)
        lib.enet_host_flush(client.host)
        end = time.monotonic() + 5
        while time.monotonic() < end and not client.disconnected:
            client.pump()
            time.sleep(0.01)
        time.sleep(0.5)

        lines = room.output().splitlines()
        member = [line for line in lines if "DIAG   member [" in line and "generated-uplink" in line]
        stat = next((line for line in lines if "STAT   " in line and "generated-uplink" in line), "")
        count = lambda pattern, text: int(re.search(pattern, text).group(1)) if re.search(pattern, text) else 0
        check("DIAG shows the member", member)
        check("DIAG shows the lost datagram as a hold", sum(count(r" up_holds (\d+) ", line) for line in member) >= 1)
        check("DIAG shows the pause as a gap no hold explains",
              sum(count(r", (\d+) unheld\)", line) for line in member) >= 1)
        check("STAT shows the hold and the pause",
              count(r" up_holds (\d+) ", stat) >= 1 and count(r", (\d+) unheld\)", stat) >= 1)
        check("each DIAG report counts its own window: together they make up the session",
              all(sum(count(pattern, line) for line in member) == count(pattern, stat)
                  for pattern in (r" up_holds (\d+) ", r", (\d+) unheld\)")))
        advice = "\n".join(line for line in lines if "DIAG   advice: " in line)
        check("DIAG advice names the member's uplink", "generated-uplink's packets to the room were held" in advice)
        check("DIAG advice names the member's stall", "generated-uplink sent no game packets" in advice)
        check("SIGTERM stops the room cleanly", room.stop())
        return results
    finally:
        if client:
            client.lib.enet_host_destroy(client.host)
        if link:
            link.close()
        room.remove()


def ping(args, temp):
    """A session's ping is what it was while the member was in the room, not only at the join, also
    with DIAG off. The way to the room gets 100 ms longer right after the join."""
    room = Room(args, temp, env={**ROOM_ENV, "EDEN_ROOM_DIAG_INTERVAL_SEC": "0"})
    link = client = None
    try:
        ip, port = room.start()
        lib = load_enet()
        time.sleep(2)
        link = DelayLink(ip, port, 0.01)
        address = Address(port=link.port)
        assert lib.enet_address_set_host_ip(C.byref(address), b"127.0.0.1") == 0
        client = Client(lib, address)

        def pump(predicate, seconds):
            end = time.monotonic() + seconds
            while time.monotonic() < end and not predicate():
                client.pump()
                time.sleep(0.005)
            return predicate()

        assert pump(lambda: client.connected, 10), "ENet connection failed"
        client.join("generated-ping")
        assert pump(lambda: client.has(JOIN_SUCCESS), 5), "join failed"
        link.delay = 0.11
        pump(lambda: False, 17)  # three samples, 5 seconds apart
        lib.enet_peer_disconnect(client.peer, 0)
        lib.enet_host_flush(client.host)
        assert pump(lambda: client.disconnected, 5), "disconnect failed"
        time.sleep(0.5)
        log = room.output()
        joined = re.search(r"JOIN   generated-ping joined  1/2 · (\d+)ms", log)
        session = next(iter(room.sessions()), {})
        if not joined or not int(joined[1]) + 50 < session.get("ping_ms", 0) <= session.get("peak_ping_ms", 0):
            print(log[-6000:], file=sys.stderr)
            raise AssertionError(f"a session's ping is measured during the session: {session}")
        return ["a session's ping is measured during the session, also with DIAG off"]
    finally:
        if client:
            client.lib.enet_host_destroy(client.host)
        if link:
            link.close()
        room.remove()


class Table:
    """A room and its clients, for tests that need a few members."""

    def __init__(self, args, temp, env):
        self.room = Room(args, temp, max_members=4, env={**ROOM_ENV, "EDEN_ROOM_DIAG_INTERVAL_SEC": "0", **env})
        self.clients = []
        self.results = []

    def __enter__(self):
        ip, port = self.room.start()
        self.lib = load_enet()
        self.address = Address(port=port)
        assert self.lib.enet_address_set_host_ip(C.byref(self.address), ip.encode()) == 0
        time.sleep(2)
        return self

    def __exit__(self, *failure):
        for client in self.clients:
            self.lib.enet_host_destroy(client.host)
        self.room.remove()

    def wait(self, predicate, seconds=5):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            for client in self.clients:
                client.pump()
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def check(self, name, ok):
        if not ok:
            print(self.room.output()[-6000:], file=sys.stderr)
            raise AssertionError(name)
        self.results.append(name)

    def connect(self):
        client = Client(self.lib, self.address)
        self.clients.append(client)
        assert self.wait(lambda: client.connected, 10), "ENet connection failed"
        return client

    def join(self, nickname):
        time.sleep(1.1)  # one join attempt per address per second
        client = self.connect()
        client.join(nickname)
        joined = JOIN_SUCCESS_AS_MOD if nickname == MODERATOR else JOIN_SUCCESS
        assert self.wait(lambda: client.has(joined)), f"{nickname} could not join"
        return client


def bans_and_now(args, temp):
    """Bans must be in the ban list at once: Eden saved it only when the room stopped. The room also
    says who is in it, and lets go of connections that never ask to join."""
    with Table(args, temp, {}) as table:
        room, check, wait = table.room, table.check, table.wait
        check("nobody is in the room yet", wait(lambda: room.now() == {}, 5))
        idle = table.connect()
        idle.send(bytes([CHAT_MESSAGE]) + string("generated-outsider"))
        started = time.monotonic()
        moderator = table.join(MODERATOR)
        member = table.join("generated-member")
        member.send(bytes([SET_GAME_INFO]) + string("Generated game") + struct.pack("!Q", 1) + string("fixture"))
        check("the room says who is in it, with their game",
              wait(lambda: room.now() == {MODERATOR: "", "generated-member": "Generated game"}, 8))
        member.send(bytes([CHAT_MESSAGE]) + string("generated\n[00:00:00] JOIN   forged"))
        check("a line break in a chat message stays in its log line",
              wait(lambda: "CHAT   generated-member: generated [00:00:00] JOIN   forged" in room.output()))
        moderator.messages.clear()
        member.send(bytes([SET_GAME_INFO]) + string("x" * 700) + struct.pack("!Q", 1) + string("fixture"))
        check("oversized game info is dropped", not wait(lambda: moderator.has(ROOM_INFORMATION, b"x" * 700), 1))
        check("a connection that never joins is ended after 10 seconds",
              wait(lambda: idle.disconnected, 15) and time.monotonic() - started > 8
              and not member.disconnected and not moderator.disconnected)
        check("nothing it sent was passed on", "generated-outsider" not in room.output())

        moderator.send(bytes([MOD_BAN]) + string("generated-member"))
        check("moderator ban", wait(lambda: member.disconnected))
        check("a ban is in the ban list at once",
              wait(lambda: room.bans()[0] == ["generated-member"] and len(room.bans()[1]) == 1))
        address = room.bans()[1][0]
        time.sleep(1.1)
        banned = table.connect()
        banned.join("generated-banned")
        check("a banned address can't join", wait(lambda: banned.has(HOST_BANNED) and banned.disconnected))
        moderator.send(bytes([MOD_UNBAN]) + string(address))
        moderator.send(bytes([MOD_UNBAN]) + string("generated-member"))
        check("an unban leaves the ban list at once", wait(lambda: room.bans() == ([], [])))
        table.join("generated-member")
        check("the player can join again", wait(lambda: "generated-member" in (room.now() or {}), 8))
        check("SIGTERM stops the room cleanly", room.stop())
        if args.binary:  # the image's /tmp goes with the container
            check("a stopped room says nothing about who is in it", room.now() is None)
        return table.results


def relay_settings(args, temp, mode, flags):
    """The other two relay modes, with unknown addresses dropped and a limit on what one member may
    relay."""
    env = {"EDEN_ROOM_RELAY_MODE": mode, "EDEN_ROOM_UNKNOWN_IP_FALLBACK": "drop", "EDEN_ROOM_RELAY_BUDGET_KBPS": "4"}
    with Table(args, temp, env) as table:
        first, second = table.join("generated-first"), table.join("generated-other")
        packet = proxy(b"\xff" * 4, UDP, 1, b"generated-game")
        first.send(packet)
        table.check(f"UDP proxy packet relayed {mode}",
                    table.wait(lambda: packet in second.messages) and second.flags[packet] == flags)
        first.send(ldn(b"\x01\x02\x03\x04", 0, b"generated-unknown-address"))
        table.check(f"packet to an unknown address dropped ({mode} room, fallback drop)",
                    not table.wait(lambda: second.has(LDN_PACKET), 1))
        second.messages.clear()
        for _ in range(12):  # 12 KB at once, with 4 allowed per second
            first.send(proxy(b"\xff" * 4, UDP, 1, os.urandom(1000)))
        table.wait(lambda: False, 0.5)
        relayed = sum(1 for message in second.messages if message[0] == PROXY_PACKET)
        table.check(f"relay limit holds ({mode} room): {relayed} of 12 packets relayed", 3 <= relayed <= 8)
        table.wait(lambda: False, 1.1)
        first.send(packet)
        table.check(f"the limited member can send again a second later ({mode} room)",
                    table.wait(lambda: packet in second.messages))
        return table.results


ROOM_PATH = "/lobby/generated-room-id-0123456789abcdef"
# A player in a lobby update, as the real lobby accepts it: nickname, game name and id, and
# username and avatarUrl only for players signed in to the lobby.
PLAYER_REQUIRED = {"nickname": str, "gameName": str, "gameId": int}
PLAYER_OPTIONAL = {"username": str, "avatarUrl": str}


def player_format_errors(player):
    """What is wrong with one player of a lobby update; empty when the lobby would accept it."""
    if not isinstance(player, dict):
        return [f"not an object: {player!r}"]
    errors = [f"unexpected key {key!r}" for key in player
              if key not in PLAYER_REQUIRED and key not in PLAYER_OPTIONAL]
    for key, kind in PLAYER_REQUIRED.items():
        if not isinstance(player.get(key), kind) or isinstance(player.get(key), bool):
            errors.append(f"{key!r} missing or not {kind.__name__}")
    for key, kind in PLAYER_OPTIONAL.items():
        if key in player and (not isinstance(player[key], kind) or not player[key]):
            errors.append(f"{key!r} must be a non-empty {kind.__name__} when present")
    return errors


class Lobby:
    """A stand-in for the lobby web service, enough for a public room to register, announce and
    delete itself. DELETE answers after delete_delay seconds, so the room is still waiting for it
    while it shuts down, and like the real lobby with an empty body and no content type. Paths
    and methods the real lobby does not serve are answered with 404 and kept in unserved. It
    answers Expect: 100-continue like the real lobby's Caddy proxy, with two interim replies, the
    second carrying headers.

    Updates are checked like the real lobby checks them: one whose players are not in the lobby's
    format is answered with 422 and kept in rejected. With drop_room_once, the first accepted
    update that lists a player is answered with 404, as when the lobby has dropped the room, and
    the room has to register again. The first registrations get first_replies, (status, content
    type, body) each, and every registration is answered after register_delay seconds. The first
    update is answered after first_update_delay seconds."""

    def __init__(self, delete_delay=1, for_container=False, drop_room_once=False, first_replies=(),
                 register_delay=0, first_update_delay=0):
        import http.server
        import threading
        lobby = self
        self.requests = []
        self.posts = []  # (path, body size, Expect header)
        self.updates = []  # the players of every accepted update
        self.rejected = []  # (body, errors) of updates answered with 422
        self.dropped = False  # whether an update was answered with 404
        self.unserved = []  # (method, path) of requests the real lobby would not serve
        self.drop_room_once = drop_room_once
        self.first_replies = list(first_replies)
        self.first_update_delay = first_update_delay

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # the server ignores Expect under HTTP/1.0

            def log_message(self, *args):
                pass

            def handle_expect_100(self):
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n"
                                 b"HTTP/1.1 100 Continue\r\nAlt-Svc: h3=\":443\"; ma=2592000\r\n"
                                 b"Server: Caddy\r\n\r\n")
                return True

            def reply(self, content_type, body, status=200):
                body = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_one(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                lobby.requests.append((self.command, self.path))
                if self.command == "POST":
                    lobby.posts.append((self.path, len(body), self.headers.get("Expect")))
                if self.command == "POST" and self.path == "/lobby" and lobby.first_replies:
                    status, content_type, reply = lobby.first_replies.pop(0)
                    self.reply(content_type, reply, status=status)
                elif self.command == "POST" and self.path == "/lobby":
                    time.sleep(register_delay)
                    self.reply("application/json", json.dumps({
                        "id": "generated-room-id-0123456789abcdef", "externalGuid": "generated-guid",
                        "address": "127.0.0.1", "name": "Generated acceptance", "owner": "generated",
                        "port": 24872, "preferredGameName": "Any Game", "preferredGameId": 0,
                        "maxPlayers": 2, "netVersion": NETWORK_VERSION, "hasPassword": True}))
                elif self.command == "POST" and self.path == ROOM_PATH:
                    self.update(body)
                elif self.command == "DELETE" and self.path == ROOM_PATH:
                    # The real lobby answers the unregistration with no content type and no body.
                    time.sleep(delete_delay)
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.command == "GET" and self.path == "/lobby":
                    self.reply("application/json", json.dumps({"rooms": []}))
                else:
                    lobby.unserved.append((self.command, self.path))
                    self.reply("text/plain", "404 page not found", status=404)

            def update(self, body):
                delay, lobby.first_update_delay = lobby.first_update_delay, 0
                time.sleep(delay)
                try:
                    players = json.loads(body).get("players")
                    errors = [] if isinstance(players, list) else ["'players' missing or not a list"]
                    for player in players if isinstance(players, list) else []:
                        errors += player_format_errors(player)
                except (ValueError, AttributeError) as error:
                    errors = [f"not a JSON object: {error}"]
                if errors:
                    lobby.rejected.append((body.decode(errors="replace"), errors))
                    self.reply("application/json", json.dumps({"errors": errors}), status=422)
                elif players and lobby.drop_room_once and not lobby.dropped:
                    lobby.dropped = True
                    self.reply("application/json", "{}", status=404)
                else:
                    lobby.updates.append(players)
                    self.reply("application/json", "{}")

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_one

        # A container reaches the runner through host.docker.internal, so listen beyond loopback then.
        self.server = http.server.ThreadingHTTPServer(("0.0.0.0" if for_container else "127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{port}"
        self.container_url = f"http://host.docker.internal:{port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def public_room(args, temp, delete_delay=1):
    """A room announced to a lobby unregisters itself when it stops; stopping must still be clean
    while that request is in flight. With a lobby slower than docker stop's 10 seconds, the room
    must give up on it in time, having saved its ban list first."""
    lobby = Lobby(delete_delay, for_container=bool(args.image))
    room = Room(args, temp, lobby=("generated", lobby))
    slow = " (slow lobby)" if delete_delay > 10 else ""
    try:
        room.start()
        end = time.monotonic() + 10
        while time.monotonic() < end and ("POST", "/lobby/generated-room-id-0123456789abcdef") not in lobby.requests:
            time.sleep(0.05)
        if ("POST", "/lobby/generated-room-id-0123456789abcdef") not in lobby.requests:
            print(room.output()[-6000:], file=sys.stderr)
            raise AssertionError("public room registered and announced")
        room.remove_ban_list()  # the room writes it again when it stops
        before_stop = len(room.output())
        stopped = room.stop()
        log = room.output()
        if not stopped or "Sanitizer" in log or "runtime error" in log:
            print(log[-20000:], file=sys.stderr)
            raise AssertionError(f"public room stops cleanly within 10 seconds while unregistering{slow}")
        if ("DELETE", "/lobby/generated-room-id-0123456789abcdef") not in lobby.requests:
            raise AssertionError("public room unregisters from the lobby when it stops")
        if not room.has_ban_list():
            raise AssertionError("public room saves its ban list when it stops")
        # The lobby's empty answer to the DELETE is a success, and a lobby too slow to answer
        # is a warning: a clean stop logs no error.
        errors = [line for line in log[before_stop:].splitlines() if "<Error>" in line]
        if errors or lobby.unserved:
            print(log[-6000:], file=sys.stderr)
            raise AssertionError(f"public room stops without logging an error{slow}: {errors} "
                                 f"unserved={lobby.unserved}")
        return [f"public room registered and announced{slow}",
                f"public room stops cleanly within 10 seconds while unregistering{slow}",
                f"public room saves its ban list when it stops{slow}",
                f"public room stops without logging an error{slow}"]
    finally:
        room.remove()
        lobby.close()


def lobby_first_registration_fails(args, temp):
    """A room that starts while the lobby is down must be listed once the lobby is back, without a
    restart. The first registration gets an error page, the second an answer that is not JSON. The
    room tries every 15 seconds, so this takes about 30."""
    lobby = Lobby(for_container=bool(args.image), first_replies=[
        (503, "text/html", "<html><body>503 Service Unavailable</body></html>"),
        (200, "application/json", "not json")])
    room = Room(args, temp, lobby=("generated", lobby))
    registrations = lambda: lobby.requests.count(("POST", "/lobby"))
    try:
        room.start()
        end = time.monotonic() + 50
        while time.monotonic() < end and not lobby.updates:
            time.sleep(0.1)
        warnings = room.output().count("Not in the lobby (")
        if registrations() != 3 or not lobby.updates or not room.running():
            print(room.output()[-6000:], file=sys.stderr)
            raise AssertionError(f"public room keeps trying to register: {lobby.requests}")
        if warnings != 1:
            print(room.output()[-6000:], file=sys.stderr)
            raise AssertionError(f"public room warns once that it is not in the lobby: {warnings} warnings")
        if not room.stop() or ("DELETE", ROOM_PATH) not in lobby.requests:
            print(room.output()[-6000:], file=sys.stderr)
            raise AssertionError("public room registered late stops cleanly and unregisters")
        return ["public room keeps trying until the lobby takes its registration",
                "public room warns once that it is not in the lobby",
                "public room registered late stops cleanly and unregisters"]
    finally:
        room.remove()
        lobby.close()


def lobby_never_answers(args, temp):
    """A room that is stopped while the lobby leaves its registration unanswered must still stop
    within docker stop's 10 seconds and save its ban list."""
    lobby = Lobby(for_container=bool(args.image), register_delay=25)
    room = Room(args, temp, lobby=("generated", lobby))
    try:
        room.start()
        end = time.monotonic() + 10
        while time.monotonic() < end and ("POST", "/lobby") not in lobby.requests:
            time.sleep(0.05)
        if ("POST", "/lobby") not in lobby.requests:
            print(room.output()[-6000:], file=sys.stderr)
            raise AssertionError("public room registers")
        room.remove_ban_list()  # the room writes it again when it stops
        if not room.stop():
            print(room.output()[-6000:], file=sys.stderr)
            raise AssertionError("public room stops cleanly within 10 seconds while registering")
        if not room.has_ban_list():
            raise AssertionError("public room saves its ban list when stopped while registering")
        return ["public room stops cleanly within 10 seconds while registering",
                "public room saves its ban list when stopped while registering"]
    finally:
        room.remove()
        lobby.close()


def lobby_ignores_an_update(args, temp):
    """A room whose update the lobby never answers must give up on it after 30 seconds and register
    again, so that it doesn't stay off the list."""
    lobby = Lobby(for_container=bool(args.image), first_update_delay=60)
    room = Room(args, temp, lobby=("generated", lobby))
    try:
        room.start()
        end = time.monotonic() + 55
        while time.monotonic() < end and not lobby.updates:
            time.sleep(0.1)
        log = room.output()
        if lobby.requests.count(("POST", "/lobby")) != 2 or not lobby.updates or not room.running():
            print(log[-6000:], file=sys.stderr)
            raise AssertionError(f"public room registers again after an unanswered update: {lobby.requests}")
        if "The lobby did not answer in time" not in log:
            print(log[-6000:], file=sys.stderr)
            raise AssertionError("the log says that the lobby did not answer")
        return ["public room registers again when the lobby doesn't answer an update"]
    finally:
        room.remove()
        lobby.close()


def large_lobby_request(args, temp):
    """Registering and announcing must work when a request reaches 1024 bytes, which is where
    cpp-httplib would add Expect: 100-continue. Its client cannot read the real lobby's two
    interim replies and reports a failed request, so the room must not ask for them."""
    lobby = Lobby(for_container=bool(args.image))
    description = "generated description " * 60
    room = Room(args, temp, env={**ROOM_ENV, "ROOM_DESCRIPTION": description},
                extra_args=["--room-description", description], lobby=("generated", lobby))
    announced = ("POST", "/lobby/generated-room-id-0123456789abcdef")
    try:
        room.start()
        end = time.monotonic() + 10
        while time.monotonic() < end and announced not in lobby.requests:
            time.sleep(0.05)
        log = room.output()
        if announced not in lobby.requests or "returned null" in log:
            print(log[-6000:], file=sys.stderr)
            raise AssertionError("public room registers with a lobby request of 1024 bytes or more")
        registers = [post for post in lobby.posts if post[0] == "/lobby"]
        if not registers or min(size for _, size, _ in registers) < 1024:
            raise AssertionError(f"the registration must be at least 1024 bytes: {registers}")
        if any(expect for _, _, expect in lobby.posts):
            raise AssertionError(f"lobby requests carry no Expect header: {lobby.posts}")
        return ["public room registers with a lobby request of 1024 bytes or more",
                "lobby requests carry no Expect header"]
    finally:
        room.remove()
        lobby.close()


def lobby_players_and_reregister(args, temp):
    """A public room with a player in it must keep its lobby listing: every update must list the
    player in the lobby's own format (the real lobby answers anything else with 422 and drops the
    room), and when the lobby has dropped the room (404) the room must register again. The room
    announces every 15 seconds, so this takes about 20."""
    lobby = Lobby(for_container=bool(args.image), drop_room_once=True)
    room = Room(args, temp, lobby=("generated", lobby))
    client = None
    lib = load_enet()
    try:
        ip, port = room.start()
        address = Address(port=port)
        assert lib.enet_address_set_host_ip(C.byref(address), ip.encode()) == 0
        time.sleep(2)
        client = Client(lib, address)

        def wait(predicate, seconds):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                client.pump()
                if predicate():
                    return True
                time.sleep(0.05)
            return False

        def check(name, ok):
            if not ok:
                print(room.output()[-6000:], file=sys.stderr)
                raise AssertionError(f"{name}: rejected={lobby.rejected} updates={lobby.updates}")

        check("ENet connection", wait(lambda: client.connected, 10))
        client.join("generated-player")
        check("player joins the public room", wait(lambda: client.has(JOIN_SUCCESS), 5))
        client.send(bytes([SET_GAME_INFO]) + string("Generated game") + struct.pack("!Q", 0x0100152000022000)
                    + string("1.0"))
        registrations = lambda: sum(1 for request in lobby.requests if request == ("POST", "/lobby"))
        check("the lobby drops the room once (404)", wait(lambda: lobby.dropped or lobby.rejected, 25))
        check("lobby updates list players in the lobby's format", not lobby.rejected)
        check("public room registers again after a 404", wait(lambda: registrations() >= 2, 5))
        check("the room's next update is accepted",
              wait(lambda: any(players for players in lobby.updates), 20))
        player = next(players for players in lobby.updates if players)[0]
        check("the update names the player and their game",
              player.get("nickname") == "generated-player" and player.get("gameName") == "Generated game"
              and player.get("gameId") == 0x0100152000022000 and "username" not in player)
        return ["lobby updates list players in the lobby's format",
                "public room registers again after the lobby drops it (404)"]
    finally:
        if client:
            lib.enet_host_destroy(client.host)
        room.remove()
        lobby.close()


VERSION_LINE = re.compile(r"Eden room server [0-9a-f]{10} \(patched\)\n")


def version(args, temp):
    """--version prints one plain line, the upstream commit the room was built from, with no log
    timestamp."""
    if args.image:
        command = ["docker", "run", "--rm", "--network", "none", "--entrypoint", "/usr/local/bin/eden-room",
                   args.image, "--version"]
    else:
        command = [args.binary, "--version"]
    result = subprocess.run(command, capture_output=True, timeout=60, env={**os.environ, "HOME": str(temp)})
    output = result.stdout.decode(errors="replace")
    if result.returncode != 0 or not VERSION_LINE.fullmatch(output):
        raise AssertionError(f"--version prints one line, 'Eden room server <commit> (patched)': "
                             f"exit {result.returncode}, {output!r}")
    return [f"--version prints {output.strip()!r}"]


def unwritable_log(args, temp):
    """A room whose log file can't be written (as on a full disk) must still stop. An error is
    flushed to the log file at once; when that flush fails, the failure is itself logged, which
    used to deadlock the logger. The invalid ban list makes the room log an error at startup."""
    def no_file_writes():
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # fail writes (EFBIG) instead of killing
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    room = Room(args, temp, preexec_fn=no_file_writes, ban_list="not a ban list\n")
    # Eden creates its log directory but not the ones above it (the image's entrypoint does)
    (Path(temp) / ".local" / "share" / "eden").mkdir(parents=True)
    try:
        room.start()
        time.sleep(2)
        if not room.running():
            raise AssertionError("room with an unwritable log keeps running")
        if not room.stop():
            raise AssertionError("room with an unwritable log stops cleanly within 10 seconds")
        return ["room with an unwritable log keeps running",
                "room with an unwritable log stops cleanly within 10 seconds"]
    finally:
        room.remove()


STRESS_ENV = {  # the live room's settings
    "EDEN_ROOM_RELAY_MODE": "unsequenced",
    "EDEN_ROOM_PEER_TIMEOUT_MIN": "8000",
    "EDEN_ROOM_PEER_TIMEOUT_MAX": "25000",
    "EDEN_ROOM_PING_INTERVAL": "100",
    "EDEN_ROOM_UNKNOWN_IP_FALLBACK": "drop",
    "EDEN_ROOM_DIAG_INTERVAL_SEC": "5",
}


def stress(args, temp, seconds):
    """Members relay LDN and proxy packets, most of them above ENet's fragment size, while others
    join, leave, vanish, stop answering and get rejected. The room has to stay up throughout and
    stop cleanly on SIGTERM under load. Returns counts of what happened."""
    import random
    rng = random.Random(args.seed)
    room = Room(args, temp, env=STRESS_ENV, max_members=8)
    clients = {}  # Client -> its state
    leaving = []  # (Client, time to destroy it): graceful disconnects still being sent
    counts = dict(joins=0, rejected=0, graceful=0, vanished=0, reset=0, frozen=0, sent=0, received=0)
    lib = None
    try:
        ip, port = room.start()
        lib = load_enet()
        address = Address(port=port)
        assert lib.enet_address_set_host_ip(C.byref(address), ip.encode()) == 0
        sources = [f"127.0.{a}.{b}" for a in range(1, 4) for b in range(2, 255)]
        last_join = {}
        time.sleep(2)

        def new_client():
            now = time.monotonic()
            source = next(s for s in rng.sample(sources, len(sources)) if now - last_join.get(s, 0) > 1.2)
            last_join[source] = now
            kind = rng.choices(["member", "wrong", "duplicate"], [8, 1, 1])[0]
            clients[Client(lib, address, source)] = dict(
                kind=kind, joined=False, sent_join=False, fake_ip=None, frozen_until=0,
                nickname=f"stress-{rng.randrange(10**6):06d}", born=now)

        def drop(client, how):
            clients.pop(client)
            counts[how] += 1
            if how == "graceful":
                lib.enet_peer_disconnect(client.peer, 0)
                lib.enet_host_flush(client.host)
                leaving.append((client, time.monotonic() + 1))
            elif how == "reset":  # the room is not told; it has to time the peer out
                lib.enet_peer_reset(client.peer)
                lib.enet_host_destroy(client.host)
            else:
                lib.enet_host_destroy(client.host)

        def relay_packet(sender, members):
            size = rng.choice([rng.randrange(40, 600), rng.randrange(1300, 1537), rng.randrange(1365, 1537)])
            target = rng.choice([b"\xff" * 4, b"\x01\x02\x03\x04"] + [m["fake_ip"] for m in members])
            broadcast = int(target == b"\xff" * 4)
            if rng.random() < 0.5:
                head = ldn(target, broadcast, b"")
            else:  # proxy: type, domain, local IP, port, domain, remote IP, port, protocol, broadcast
                head = (bytes([PROXY_PACKET, 0]) + sender["fake_ip"] + b"\x30\x39"
                        + b"\0" + target + b"\x30\x39" + b"\x01" + bytes([broadcast]))
            return head + rng.randbytes(size - len(head))

        end = time.monotonic() + seconds
        while time.monotonic() < end:
            now = time.monotonic()
            if not room.running():
                print(room.output()[-20000:], file=sys.stderr)
                raise AssertionError("the room died under load")
            while len(clients) < 12:
                new_client()
            for client, until in list(leaving):
                if now > until:
                    leaving.remove((client, until))
                    lib.enet_host_destroy(client.host)
                else:
                    client.pump()
            members = [state for state in clients.values() if state["joined"]]
            for client, state in list(clients.items()):
                if state["frozen_until"]:  # no acks, no pings: the room times the peer out
                    if now > state["frozen_until"]:
                        drop(client, "vanished")
                    continue
                client.pump()
                if client.disconnected:
                    clients.pop(client)
                    lib.enet_host_destroy(client.host)
                    continue
                for message in client.messages:
                    if message[:1] in (bytes([LDN_PACKET]), bytes([PROXY_PACKET])):
                        counts["received"] += 1
                    elif message[:1] in (bytes([JOIN_SUCCESS]), bytes([JOIN_SUCCESS_AS_MOD])):
                        state["joined"], state["fake_ip"] = True, message[1:5]
                        counts["joins"] += 1
                    elif message[:1] in (bytes([WRONG_PASSWORD]), bytes([ROOM_IS_FULL]), bytes([NAME_COLLISION])):
                        counts["rejected"] += 1
                client.messages.clear()
                if client.connected and not state["sent_join"]:
                    state["sent_join"] = True
                    if state["kind"] == "wrong":
                        client.join(state["nickname"], password="wrong")
                    elif state["kind"] == "duplicate" and members:
                        client.join(rng.choice(members)["nickname"])
                    else:
                        client.join(state["nickname"])
                if not state["joined"]:
                    if now - state["born"] > 6:
                        drop(client, "vanished")
                    continue
                for _ in range(rng.choice([0, 1, 1, 2, 4])):
                    client.send(relay_packet(state, members))
                    counts["sent"] += 1
                roll = rng.random()
                if roll < 0.002:
                    drop(client, "graceful")
                elif roll < 0.004:
                    drop(client, "vanished")
                elif roll < 0.005:
                    drop(client, "reset")
                elif roll < 0.006:
                    state["frozen_until"] = now + rng.uniform(3, 30)
                    counts["frozen"] += 1
                elif roll < 0.008:
                    client.send(bytes([CHAT_MESSAGE]) + string("stress chat"))
            time.sleep(0.002)

        # SIGTERM while members are still sending.
        members = [state for state in clients.values() if state["joined"]]
        for client, state in clients.items():
            if state["joined"] and not state["frozen_until"]:
                for _ in range(20):
                    client.send(relay_packet(state, members))
        stopped = room.stop()
        log = room.output()
        reports = [line for line in log.splitlines() if "Sanitizer" in line or "runtime error" in line]
        if reports or not stopped:
            print(log[-20000:], file=sys.stderr)
            raise AssertionError("sanitizer report" if reports else "SIGTERM did not stop the room cleanly")
        return counts
    finally:
        if lib:
            for client in list(clients) + [client for client, _ in leaving]:
                lib.enet_host_destroy(client.host)
        room.remove()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--image", help="Docker image to run")
    target.add_argument("--binary", help="eden-room executable to run")
    parser.add_argument("--stress", type=float, metavar="SECONDS",
                        help="instead of the checks, load the room with the live settings and member churn")
    parser.add_argument("--seed", type=int, default=1, help="random seed for --stress")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="eden-protocol-") as temp:
        if args.stress:
            print("stress ok:", stress(args, temp, args.stress))
            return
        for name in version(args, temp):
            print("ok:", name)
        for name in run(args, temp):
            print("ok:", name)
    with tempfile.TemporaryDirectory(prefix="eden-protocol-") as temp:
        for name in uplink(args, temp):
            print("ok:", name)
    for scenario in (ping, bans_and_now, lambda *a: relay_settings(*a, "sequenced", 0),
                     lambda *a: relay_settings(*a, "reliable", RELIABLE)):
        with tempfile.TemporaryDirectory(prefix="eden-protocol-") as temp:
            for name in scenario(args, temp):
                print("ok:", name)
    for delete_delay in (1, 25):
        with tempfile.TemporaryDirectory(prefix="eden-protocol-") as temp:
            for name in public_room(args, temp, delete_delay):
                print("ok:", name)
    for lobby_test in (lobby_first_registration_fails, lobby_never_answers, lobby_ignores_an_update,
                       large_lobby_request, lobby_players_and_reregister):
        with tempfile.TemporaryDirectory(prefix="eden-protocol-") as temp:
            for name in lobby_test(args, temp):
                print("ok:", name)
    if args.binary:  # needs a resource limit set on the room's own process
        with tempfile.TemporaryDirectory(prefix="eden-protocol-") as temp:
            for name in unwritable_log(args, temp):
                print("ok:", name)


if __name__ == "__main__":
    main()
