"""Regression tests for automatic HID reconnection after a deck power-cycle."""

from __future__ import annotations

import asyncio
import json

import pytest

from ulanzi_linux.domain.button_config import ButtonConfig
from ulanzi_linux.domain.commands import IncomingCommand, OutgoingCommand, SmallWindowMode
from ulanzi_linux.domain.events import ButtonEvent
from ulanzi_linux.infrastructure.hid_transport import (
    DeviceNotFoundError,
    TransportReconnectExhaustedError,
)
from ulanzi_linux.infrastructure.packet import PACKET_SIZE
from ulanzi_linux.infrastructure.ulanzi_d200 import UlanziD200Device


class FakeTransport:
    def __init__(
        self,
        *,
        read_results: list[bytes | Exception | None] | None = None,
        write_failures: int = 0,
    ) -> None:
        self.read_results = list(read_results or [])
        self.write_failures = write_failures
        self.writes: list[bytes] = []
        self.closed = False

    async def read(self, length: int) -> bytes | None:
        assert length == PACKET_SIZE
        if self.read_results:
            result = self.read_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        await asyncio.sleep(0)
        return None

    async def write(self, packet: bytes) -> None:
        if self.write_failures > 0:
            self.write_failures -= 1
            raise OSError("device disconnected")
        self.writes.append(packet)

    async def close(self) -> None:
        self.closed = True


class PausingButtonTransport(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.button_upload_started = asyncio.Event()
        self.resume_button_upload = asyncio.Event()

    async def write(self, packet: bytes) -> None:
        self.writes.append(packet)
        if (
            packet[:3] == b"\x00\x7c\x7c"
            and int.from_bytes(packet[3:5], "big")
            == int(OutgoingCommand.SET_BUTTONS)
            and not self.button_upload_started.is_set()
        ):
            self.button_upload_started.set()
            await self.resume_button_upload.wait()


def _build_button_packet(*, index: int, pressed: bool, state: int = 0x00) -> bytes:
    header = b"\x7c\x7c" + int(IncomingCommand.BUTTON).to_bytes(2, "big")
    length_wire = (4).to_bytes(4, "little")
    payload = bytes([state, index, 0x01, 0x01 if pressed else 0x00])
    return (header + length_wire + payload).ljust(PACKET_SIZE, b"\x00")


def _framed_command_codes(writes: list[bytes]) -> list[int]:
    codes: list[int] = []
    for packet in writes:
        if packet[:3] != b"\x00\x7c\x7c":
            continue
        codes.append(int.from_bytes(packet[3:5], "big"))
    return codes


def _framed_payloads(writes: list[bytes]) -> list[bytes]:
    payloads: list[bytes] = []
    for packet in writes:
        if packet[:3] != b"\x00\x7c\x7c":
            continue
        payloads.append(packet[9:].rstrip(b"\x00"))
    return payloads


def _raw_small_window_payloads(writes: list[bytes]) -> list[bytes]:
    payloads: list[bytes] = []
    for packet in writes:
        if packet[:3] != b"\x00\x7c\x7c":
            continue
        code = int.from_bytes(packet[3:5], "big")
        if code != int(OutgoingCommand.SET_SMALL_WINDOW_DATA):
            continue
        length = int.from_bytes(packet[5:9][::-1], "big")
        payloads.append(packet[9 : 9 + length])
    return payloads


@pytest.mark.asyncio
async def test_concurrent_commands_do_not_interrupt_chunked_button_upload() -> None:
    transport = PausingButtonTransport()
    device = UlanziD200Device(transport)

    upload = asyncio.create_task(
        device.set_buttons((ButtonConfig(index=0, label="A"),))
    )
    await transport.button_upload_started.wait()
    background = asyncio.create_task(
        device.set_small_window_mode(SmallWindowMode.BACKGROUND)
    )
    await asyncio.sleep(0)

    assert not background.done()
    transport.resume_button_upload.set()
    await asyncio.gather(upload, background)
    await device.close()

    codes = _framed_command_codes(transport.writes)
    assert codes[-2:] == [
        int(OutgoingCommand.SET_BUTTONS),
        int(OutgoingCommand.SET_SMALL_WINDOW_DATA),
    ]


@pytest.mark.asyncio
async def test_write_failure_reconnects_and_replays_cached_state() -> None:
    first = FakeTransport()
    second = FakeTransport()
    factory_calls = 0

    def factory() -> FakeTransport:
        nonlocal factory_calls
        factory_calls += 1
        return second

    device = UlanziD200Device(
        first,
        transport_factory=factory,
        reconnect_poll_interval_s=0.001,
    )

    await device.set_brightness(42)
    await device.set_buttons((ButtonConfig(index=0, label="A"),))
    await device.set_small_window_mode(SmallWindowMode.STATS)

    first.write_failures = 1
    await device.set_small_window_data(cpu=11, mem=22, gpu=0, time_str="18:42")
    await device.close()

    assert factory_calls == 1
    assert first.closed is True
    codes = _framed_command_codes(second.writes)
    assert int(OutgoingCommand.SET_BRIGHTNESS) in codes
    assert int(OutgoingCommand.SET_LABEL_STYLE) in codes
    assert int(OutgoingCommand.SET_BUTTONS) in codes
    assert int(OutgoingCommand.SET_SMALL_WINDOW_DATA) in codes
    payloads = _raw_small_window_payloads(second.writes)
    assert b"0|11|22|18:42|0" in payloads


@pytest.mark.asyncio
async def test_write_failure_reconnects_and_replays_cached_clock_state() -> None:
    first = FakeTransport()
    second = FakeTransport()
    factory_calls = 0

    def factory() -> FakeTransport:
        nonlocal factory_calls
        factory_calls += 1
        return second

    device = UlanziD200Device(
        first,
        transport_factory=factory,
        reconnect_poll_interval_s=0.001,
    )

    await device.set_small_window_mode(SmallWindowMode.CLOCK)

    first.write_failures = 1
    await device.set_small_window_data(
        cpu=0,
        mem=0,
        gpu=0,
        time_str="18:42:00",
    )
    await device.close()

    assert factory_calls == 1
    assert first.closed is True
    payloads = _raw_small_window_payloads(second.writes)
    assert b"1|0|0|18:42:00|0" in payloads


@pytest.mark.asyncio
async def test_background_mode_uses_ascii_payload_and_restores_after_reconnect() -> None:
    first = FakeTransport()
    second = FakeTransport()
    device = UlanziD200Device(
        first,
        transport_factory=lambda: second,
        reconnect_poll_interval_s=0.001,
    )

    await device.set_small_window_mode(SmallWindowMode.BACKGROUND)
    first.write_failures = 1
    await device.keep_alive()
    await device.close()

    assert b"2|0|0|00:00:00|0" in _raw_small_window_payloads(first.writes)
    assert b"2|0|0|00:00:00|0" in _raw_small_window_payloads(second.writes)


@pytest.mark.asyncio
async def test_first_button_upload_applies_default_label_style() -> None:
    transport = FakeTransport()
    device = UlanziD200Device(transport)

    await device.set_buttons((ButtonConfig(index=0, label="A"),))
    await device.close()

    codes = _framed_command_codes(transport.writes)
    assert codes[:2] == [
        int(OutgoingCommand.SET_LABEL_STYLE),
        int(OutgoingCommand.SET_BUTTONS),
    ]
    payloads = _framed_payloads(transport.writes)
    label_style = json.loads(payloads[0].decode("utf-8"))
    assert label_style["ShowTitle"] is True


@pytest.mark.asyncio
async def test_read_loop_reconnects_and_resumes_events() -> None:
    first = FakeTransport(read_results=[OSError("device disappeared")])
    second = FakeTransport(
        read_results=[_build_button_packet(index=4, pressed=True)]
    )
    factory_calls = 0

    def factory() -> FakeTransport:
        nonlocal factory_calls
        factory_calls += 1
        if factory_calls == 1:
            raise DeviceNotFoundError("USB device is still disconnected")
        return second

    device = UlanziD200Device(
        first,
        transport_factory=factory,
        reconnect_poll_interval_s=0.001,
    )
    device._start_read_loop()

    async def next_event() -> ButtonEvent:
        async for event in device.events():
            if isinstance(event, ButtonEvent):
                return event
        raise AssertionError("event stream ended unexpectedly")

    event = await asyncio.wait_for(next_event(), timeout=0.5)
    await device.close()

    assert factory_calls == 2
    assert first.closed is True
    assert event.index == 4
    assert event.pressed is True


async def test_reader_reports_exhausted_recovery_to_event_consumer() -> None:
    first = FakeTransport(read_results=[OSError("device disappeared")])

    def factory() -> FakeTransport:
        raise DeviceNotFoundError("USB device is still disconnected")

    device = UlanziD200Device(
        first, transport_factory=factory, reconnect_poll_interval_s=0, max_reconnect_attempts=2
    )
    try:
        device._start_read_loop()
        with pytest.raises(TransportReconnectExhaustedError, match="after 2 attempts"):
            await asyncio.wait_for(anext(device.events()), timeout=0.5)
    finally:
        await device.close()

    assert first.closed
