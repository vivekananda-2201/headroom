#!/usr/bin/env python3
"""Standalone SIP qualification probe driver executed over a private VPC address."""

from __future__ import annotations

import argparse
import asyncio
import audioop
import hashlib
import ipaddress
import json
import math
import os
import random
import re
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

BURST_SECONDS = (1, 2, 3, 4)
PHRASES = (
    "Please call me back.",
    "Can you send that information to me again today?",
    "I want to check the details with my family before making a decision.",
    "I have been trying to understand the amount you mentioned and would like to know when the next payment is due.",
)


def new_report(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    latest = max(
        (
            int(path.stem[10:])
            for path in directory.glob("benchmark-*.md")
            if path.stem[10:].isdigit()
        ),
        default=0,
    )
    while True:
        latest += 1
        path = directory / f"benchmark-{latest:04d}.md"
        try:
            with path.open("x", encoding="utf-8") as report:
                report.write("# Node load benchmark\n\nRun in progress.\n")
        except FileExistsError:
            continue
        return path


def speech(text: str, seconds: int, rate: int) -> bytes:
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"flite=text={text}:voice=slt",
            "-af",
            "apad",
            "-t",
            str(seconds),
            "-ar",
            str(rate),
            "-ac",
            "1",
            "-f",
            "s16le",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return result.stdout


def fixture_speech(text: str, seconds: int, sample_rate: int) -> bytes:
    try:
        return speech(text, seconds, sample_rate)
    except subprocess.CalledProcessError as exc:
        if b"No such filter: 'flite'" not in exc.stderr:
            raise
        with tempfile.TemporaryDirectory() as folder:
            wave = Path(folder) / "speech.wav"
            subprocess.run(
                ["flite", "-voice", "slt", "-t", text, "-o", str(wave)],
                check=True,
                capture_output=True,
                timeout=20,
            )
            return subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(wave),
                    "-af",
                    "apad",
                    "-t",
                    str(seconds),
                    "-ar",
                    str(sample_rate),
                    "-ac",
                    "1",
                    "-f",
                    "s16le",
                    "pipe:1",
                ],
                check=True,
                capture_output=True,
                timeout=20,
            ).stdout


def load_fixture_clips(
    cache_dir: Path,
    sample_rate: int = 8000,
    phrases: tuple[str, ...] = PHRASES,
    durations: tuple[int, ...] = BURST_SECONDS,
    synth=fixture_speech,
) -> list[bytes]:
    cache_path = Path(cache_dir)
    cache_path.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(
        json.dumps(
            {
                "v": 1,
                "sample_rate": sample_rate,
                "phrases": list(phrases),
                "durations": list(durations),
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:12]
    clips: list[bytes] = []
    for index, (text, seconds) in enumerate(zip(phrases, durations)):
        clip_path = cache_path / f"clip-{index}-{seconds}s-{digest}.pcm"
        expected_bytes = seconds * sample_rate * 2
        if clip_path.exists():
            data = clip_path.read_bytes()
            if len(data) == expected_bytes:
                clips.append(data)
                continue
        data = synth(text, seconds, sample_rate)
        fd, tmp_name = tempfile.mkstemp(prefix=".clip-", suffix=".pcm", dir=cache_path)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, clip_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        clips.append(data)
    return clips


def burst_starts(duration: int) -> tuple[int, ...]:
    if duration >= 58:
        return (8, 21, 35, 49)
    if duration >= 50:
        return (7, 19, 31, 43)
    return tuple(max(1, int(duration * frac)) for frac in (0.12, 0.34, 0.58, 0.82))


class Line(asyncio.DatagramProtocol):
    def __init__(self, remote: tuple[str, int], codec: int) -> None:
        self.remote, self.codec = remote, codec
        self.ready = asyncio.Event()
        self.closed = False
        self.cut_short = False
        self.active_reply: float | None = None
        self.latencies: list[float] = []
        self.encoded_frames = 0
        self.uncertain = False

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, address) -> None:
        if address != self.remote or len(data) < 13 or data[0] >> 6 != 2 or data[1] & 127 != self.codec:
            return
        start = 12 + 4 * (data[0] & 15)
        if data[0] & 16:
            if len(data) < start + 4:
                return
            start += 4 + 4 * int.from_bytes(data[start + 2 : start + 4], "big")
        payload = data[start:]
        if data[0] & 32 and payload:
            payload = payload[: -payload[-1]]
        if not self.active_reply or not payload:
            return
        decode = audioop.ulaw2lin if self.codec == 0 else audioop.alaw2lin
        if audioop.rms(decode(payload, 2), 2) > 250:
            self.latencies.append((time.monotonic() - self.active_reply) * 1000)
            self.active_reply = None

    async def media(self, start: float, duration: int, clips: list[bytes], index: int) -> None:
        if self.closed:
            return
        encode = audioop.lin2ulaw if self.codec == 0 else audioop.lin2alaw
        silence = encode(b"\0" * 320, 2)
        scheduled: dict[int, bytes] = {}
        starts = burst_starts(duration)
        offsets = random.Random(index).sample(range(1, 51), 4)
        order = random.Random(index).sample(range(len(clips)), len(clips))
        last_frames: set[int] = set()
        for second, offset, clip_number in zip(starts, offsets, order):
            clip = clips[clip_number]
            first = second * 50 + offset
            for i in range(0, len(clip), 320):
                scheduled[first + i // 320] = encode(clip[i : i + 320], 2)
            last_active = max(
                i for i in range(0, len(clip), 320) if audioop.rms(clip[i : i + 320], 2) > 160
            )
            last_frames.add(first + last_active // 320 + 1)
        seq, stamp, source = secrets.randbits(16), secrets.randbits(32), secrets.randbits(32)
        for frame in range(duration * 50):
            deadline = start + frame * 0.02
            lag = deadline - time.monotonic()
            if lag > 0:
                await asyncio.sleep(lag)
            now = time.monotonic()
            if self.closed:
                self.cut_short = True
                return
            if now - deadline >= 0.2:
                self.uncertain = True
                return
            if frame in last_frames:
                self.active_reply = now
            packet = struct.pack(
                "!BBHII",
                0x80,
                self.codec,
                (seq + frame) % 65536,
                (stamp + frame * 160) % (1 << 32),
                source,
            )
            self.transport.sendto(packet + scheduled.get(frame, silence), self.remote)
            self.encoded_frames += 1


def parse_sip(data: bytes) -> tuple[str, dict[str, list[str]], str]:
    head, _, body = data.decode("utf-8", errors="strict").partition("\r\n\r\n")
    first, *lines = head.split("\r\n")
    headers: dict[str, list[str]] = {}
    for line in lines:
        key, sep, value = line.partition(":")
        if sep:
            headers.setdefault(key.lower(), []).append(value.strip())
    return first.split()[0], headers, body


class Switch(asyncio.DatagramProtocol):
    def __init__(self, host: str, peer: str, on_ready=None) -> None:
        self.host, self.peer = host, peer
        self.on_ready = on_ready
        self.lines: dict[str, Line] = {}
        self.invites: dict[str, bytes] = {}
        self.connections: set[asyncio.Task] = set()
        self.enabled = True
        self.lock = asyncio.Lock()

    def connection_made(self, transport) -> None:
        self.transport = transport
        self.port = transport.get_extra_info("sockname")[1]

    def datagram_received(self, data: bytes, address) -> None:
        if address[0] != self.peer or not self.enabled:
            return
        try:
            method, headers, body = parse_sip(data)
            session = headers["call-id"][0]
            task = asyncio.create_task(self.answer(method, headers, body, session, address))
            self.connections.add(task)
            task.add_done_callback(self.connections.discard)
        except (UnicodeDecodeError, IndexError, KeyError):
            return

    def response(self, heads: dict[str, list[str]], code: str, body: str = "") -> bytes:
        identifier = heads["call-id"][0]
        dest = heads["to"][0]
        if ";tag=" not in dest:
            dest += ";tag=probe-" + re.sub(r"\W", "", identifier)[-24:]
        lines = [
            f"SIP/2.0 {code}",
            *(f"Via: {value}" for value in heads["via"]),
            "From: " + heads["from"][0],
            "To: " + dest,
            "Call-ID: " + identifier,
            "CSeq: " + heads["cseq"][0],
            f"Contact: <sip:fixture@{self.host}:{self.port}>",
        ]
        if body:
            lines.append("Content-Type: application/sdp")
        lines.append(f"Content-Length: {len(body.encode())}")
        return ("\r\n".join(lines) + "\r\n\r\n" + body).encode()

    async def answer(self, method: str, headers: dict[str, list[str]], body: str, session: str, address) -> None:
        async with self.lock:
            if method == "INVITE":
                if session in self.invites:
                    self.transport.sendto(self.invites[session], address)
                    return
                ip = re.search(r"c=IN IP4 ([\d.]+)", body)
                audio = re.search(r"m=audio (\d+) RTP/AVP ([\d ]+)", body)
                if not ip or ip[1] != self.peer or not audio or not set(audio[2].split()) & {"0", "8"}:
                    self.transport.sendto(self.response(headers, "488 Not Acceptable Here"), address)
                    return
                codec = 0 if "0" in audio[2].split() else 8
                rtp, line = await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: Line((ip[1], int(audio[1])), codec),
                    local_addr=(self.host, 0),
                )
                port = rtp.get_extra_info("sockname")[1]
                name = "PCMU" if codec == 0 else "PCMA"
                sdp = (
                    f"v=0\r\no=fixture 1 1 IN IP4 {self.host}\r\ns=Probe test\r\n"
                    f"c=IN IP4 {self.host}\r\nt=0 0\r\n"
                    f"m=audio {port} RTP/AVP {codec}\r\na=rtpmap:{codec} {name}/8000\r\n"
                    f"a=sendrecv\r\na=ptime:20\r\n"
                )
                self.lines[session] = line
                self.invites[session] = self.response(headers, "200 OK", sdp)
                self.transport.sendto(self.invites[session], address)
            elif method == "ACK" and session in self.lines:
                line = self.lines[session]
                if not line.ready.is_set():
                    line.ready.set()
                    if self.on_ready is not None:
                        self.on_ready(line)
            elif method in ("BYE", "CANCEL", "OPTIONS"):
                self.transport.sendto(self.response(headers, "200 OK"), address)
                if method != "OPTIONS" and session in self.lines:
                    self.lines[session].closed = True


async def probe(args: argparse.Namespace) -> dict[str, object]:
    endpoint = urlsplit(args.endpoint)
    peer = socket.gethostbyname(endpoint.hostname or "")
    host = os.environ["QUALIFY_SIP_BIND"]
    if endpoint.scheme != "https" or not all(ipaddress.ip_address(addr).is_private for addr in (host, peer)):
        raise ValueError("Qualification requires private HTTPS and SIP addresses")
    clips = load_fixture_clips(args.reports / ".speech-cache") if args.phase == "media" else []
    media_tasks: list[asyncio.Task] = []
    ready_order = 0

    def start_media(line: Line) -> None:
        nonlocal ready_order
        if args.phase != "media":
            return
        idx = ready_order
        ready_order += 1
        media_tasks.append(asyncio.create_task(line.media(time.monotonic() + 0.3, args.duration, clips, idx)))

    sip_port = int(os.getenv("QUALIFY_SIP_PORT", "5070"))
    transport, switch = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: Switch(host, peer, on_ready=start_media),
        local_addr=(host, sip_port),
    )
    headers = {"Authorization": "Bearer " + os.environ[args.token_env]}
    ca_file = os.getenv(args.ca_file_env, "") if args.ca_file_env else os.getenv("QUALIFY_CA_FILE", "")
    url = args.endpoint.rstrip("/") + "/internal/v1/qualification"
    run = None
    try:
        async with httpx.AsyncClient(headers=headers, verify=ca_file or True, timeout=20) as client:
            try:
                response = await client.post(url, json={"calls": args.calls})
                response.raise_for_status()
                run = url + "/" + response.json()["id"]
                deadline = time.monotonic() + args.setup_timeout
                while time.monotonic() < deadline:
                    lines = [line for line in switch.lines.values() if line.ready.is_set() and not line.closed]
                    if len(lines) == args.calls:
                        break
                    await asyncio.sleep(0.1)
                await asyncio.sleep(2)
                lines = [line for line in switch.lines.values() if line.ready.is_set() and not line.closed]
                final = 0
                if args.phase == "media":
                    if len(lines) == args.calls:
                        await asyncio.gather(*media_tasks)
                        if any(line.uncertain for line in lines):
                            raise RuntimeError("SIP load generator missed a real-time deadline")
                        final = sum(
                            line.encoded_frames == args.duration * 50 and not line.closed
                            for line in lines
                        )
                    else:
                        for task in media_tasks:
                            task.cancel()
                        await asyncio.gather(*media_tasks, return_exceptions=True)
                status = await client.get(run)
                status.raise_for_status()
                stats = status.json()
                latencies = sorted(value for line in lines for value in line.latencies)
                observed = min(stats["connected"], len(lines))
                return {
                    "requested": args.calls,
                    "admitted": observed,
                    "completed": final,
                    "expected_turns": args.calls * len(BURST_SECONDS),
                    "audible_replies": len(latencies),
                    "disconnects": sum(line.closed for line in switch.lines.values()),
                    "p95_reply_ms": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else 0,
                    "cpu_fraction": stats["cpu"],
                    "memory_fraction": stats["memory"],
                    "transcoded_both_directions": stats["opus_rooms"] == args.calls and len(latencies) > 0,
                }
            finally:
                for task in media_tasks:
                    if not task.done():
                        task.cancel()
                if media_tasks:
                    await asyncio.gather(*media_tasks, return_exceptions=True)
                if run:
                    cleanup = await client.delete(run, timeout=max(35.0, float(args.setup_timeout)))
                    cleanup.raise_for_status()
    finally:
        switch.enabled = False
        await asyncio.gather(*switch.connections, return_exceptions=True)
        for line in switch.lines.values():
            line.transport.close()
        transport.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("node", "endpoint", "token-env", "phase"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--ca-file-env", default="")
    for flag in ("calls", "setup-timeout", "duration"):
        parser.add_argument("--" + flag, type=int, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    args = parser.parse_args()
    report = new_report(args.reports)
    try:
        result = asyncio.run(probe(args))
    except Exception as exc:
        report.write_text(f"# {args.node} qualification\n\nInconclusive. {type(exc).__name__} {exc}\n", encoding="utf-8")
        raise
    rows = [f"| {field} | {value} |" for field, value in result.items()]
    report.write_text(
        "\n".join([f"# {args.node} {args.phase} qualification", "", "| Metric | Value |", "| --- | --- |", *rows, ""]),
        encoding="utf-8",
    )
    print(f"Qualification report {report}", file=sys.stderr)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
