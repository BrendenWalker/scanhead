import asyncio
import logging
import time

import pytest

from scanhead.protocol import Target
from scanhead.radio import Radio, RadioError
from scanhead.xmlutil import XmlAssembler, flatten_glt, parse_xml, split_frame


class FakeScannerProtocol(asyncio.DatagramProtocol):
    def __init__(self, replies: dict[str, list[bytes]]):
        self.replies = replies
        self.transport = None
        self.received: list[str] = []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        cmd = data.decode("ascii").strip().rstrip("\r")
        self.received.append(cmd)
        name = cmd.split(",", 1)[0]
        if cmd in self.replies:
            packets = self.replies[cmd]
        elif name in self.replies:
            packets = self.replies[name]
        else:
            self.transport.sendto(f"{name},NG\r".encode(), addr)
            return
        if packets is None:
            return
        for packet in packets:
            self.transport.sendto(packet, addr)


async def _serve(replies: dict[str, list[bytes]]):
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.create_datagram_endpoint(
        lambda: FakeScannerProtocol(replies),
        local_addr=("127.0.0.1", 0),
    )
    port = transport.get_extra_info("sockname")[1]
    return transport, port, protocol


def _identify():
    return {
        "MDL": [b"MDL,BCD536HP\r"],
        "VER": [b"VER,Version 1.28.14\r"],
        "PSI,0": [b"PSI,OK\r"],
        "PSI,500": [b"PSI,OK\r"],
    }


async def _mdl_and_gsi():
    gsi = (
        b'GSI,<XML>,\r<?xml version="1.0" encoding="utf-8"?>\r'
        b'<ScannerInfo Mode="Scan Mode" V_Screen="conventional_scan">'
        b'<Property VOL="3" SQL="11" Mute="Unmute" Sig="2" Rssi="1.2" />'
        b'<System Name="Test" Index="1" Hold="Off" />'
        b"</ScannerInfo>\r"
    )
    replies = {**_identify(), "GSI": [gsi]}
    server, port, _ = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        assert radio.model == "BCD536HP"
        status = await radio.gsi()
        assert status["property"]["VOL"] == "3"
        assert status["system"]["Name"] == "Test"
        assert status["target"] == {"tkw": "SYS", "xxx1": "1", "xxx2": ""}
    finally:
        await radio.close()
        server.close()


async def _glt_multipart():
    pkt1 = (
        b'GLT,<XML>,\r<?xml version="1.0" encoding="utf-8"?>\r<GLT>'
        b'<FL Index="0" Name="Reno" />'
        b'<Footer No="1" EOT="0"/></GLT>\r'
    )
    pkt2 = (
        b'GLT,<XML>,\r<?xml version="1.0" encoding="utf-8"?>\r<GLT>'
        b'<FL Index="1" Name="Other" />'
        b'<Footer No="2" EOT="1"/></GLT>\r'
    )
    replies = {**_identify(), "GLT,FL": [pkt1, pkt2]}
    server, port, _ = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        glt = await radio.glt("FL")
        assert [item["Name"] for item in glt["items"]] == ["Reno", "Other"]
    finally:
        await radio.close()
        server.close()


async def _key_vol_hold_and_ng():
    replies = {
        **_identify(),
        "KEY,E,P": [b"KEY,OK\r"],
        "VOL": [b"VOL,4\r"],
        "VOL,12": [b"VOL,OK\r"],
        "HLD,SYS,1,": [b"HLD,OK\r"],
    }
    server, port, proto = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        assert await radio.key("E", "P") == ["KEY", "OK"]
        assert await radio.vol() == 4
        replies["VOL"] = [b"VOL,12\r"]
        assert await radio.vol(12) == 12
        assert await radio.hold(Target("SYS", "1", "")) == ["HLD", "OK"]
        with pytest.raises(RadioError, match="NG"):
            await radio.command("NADA", expect_xml=False)
        assert "KEY,E,P" in proto.received
        assert "HLD,SYS,1," in proto.received
    finally:
        await radio.close()
        server.close()


async def _psi_broadcast():
    psi = (
        b'PSI,<XML>,\r<?xml version="1.0" encoding="utf-8"?>\r'
        b'<ScannerInfo Mode="Scan Mode">'
        b'<Property VOL="9" />'
        b'<System Name="PSI Sys" Index="2" />'
        b"</ScannerInfo>\r"
    )
    replies = {**_identify(), "PSI,500": [b"PSI,OK\r", psi]}
    server, port, _ = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2, psi_interval_ms=500)
    try:
        await radio.start()
        queue = radio.subscribe()
        await radio.psi_start(500)
        payload = await asyncio.wait_for(queue.get(), 2)
        assert payload["source"] == "PSI"
        assert payload["property"]["VOL"] == "9"
        assert payload["target"]["tkw"] == "SYS"
        assert radio.psi_age_s() is not None
        snap = await radio.snapshot()
        assert snap["property"]["VOL"] == "9"
    finally:
        await radio.close()
        server.close()


def test_radio_mdl_and_gsi():
    asyncio.run(_mdl_and_gsi())


def test_radio_glt_multipart():
    asyncio.run(_glt_multipart())


def test_radio_key_vol_hold_and_ng():
    asyncio.run(_key_vol_hold_and_ng())


def test_radio_psi_broadcast():
    asyncio.run(_psi_broadcast())


def test_radio_rejects_bad_args():
    radio = Radio("127.0.0.1", 9)

    async def _run():
        with pytest.raises(RadioError, match="unknown GLT"):
            await radio.glt("NOPE")
        with pytest.raises(RadioError, match="parent"):
            await radio.glt("SYS")
        with pytest.raises(RadioError, match="key mode"):
            await radio.key("E", "X")
        with pytest.raises(RadioError, match="avoid status"):
            await radio.avoid(9)
        with pytest.raises(RadioError, match="jump mode"):
            await radio.jump_mode("NOT_A_MODE")
        with pytest.raises(RadioError, match="100 entries"):
            await radio.quick_keys("FQK", values=[1, 2])

    asyncio.run(_run())


def test_unreachable_radio_records_last_error():
    async def _run():
        radio = Radio("127.0.0.1", 1, timeout_s=0.2)
        await radio.start()
        assert radio.model == ""
        assert radio.last_error == "timeout waiting for MDL"
        await radio.close()

    asyncio.run(_run())


def test_snapshot_fails_fast_after_recent_timeout():
    async def _run():
        radio = Radio("127.0.0.1", 1, timeout_s=5)
        radio.last_error = "timeout waiting for MDL"
        radio._error_at = __import__("time").monotonic()
        with pytest.raises(RadioError, match="timeout waiting for MDL"):
            await radio.snapshot(force=True)

    asyncio.run(_run())


def test_successful_command_clears_last_error():
    async def _run():
        replies = {**_identify()}
        server, port, _ = await _serve(replies)
        radio = Radio("127.0.0.1", port, timeout_s=2)
        try:
            radio.last_error = "timeout waiting for MDL"
            await radio.start()
            assert radio.model == "BCD536HP"
            assert radio.last_error is None
        finally:
            await radio.close()
            server.close()

    asyncio.run(_run())


async def _close_goodbye_logs_reply(caplog):
    replies = _identify()
    server, port, proto = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        with caplog.at_level("INFO", logger="scanhead.radio"):
            await radio.close()
        assert "PSI,0" in proto.received
        assert any("control goodbye: PSI,0 sent, reply=" in r.message for r in caplog.records)
        assert radio._transport is None
        await radio.close()  # idempotent
    finally:
        server.close()


async def _close_goodbye_logs_no_reply(caplog):
    replies = {**_identify(), "PSI,0": None}
    server, port, proto = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        with caplog.at_level("INFO", logger="scanhead.radio"):
            await radio.close()
        assert "PSI,0" in proto.received
        assert any("control goodbye: PSI,0 sent, no reply" in r.message for r in caplog.records)
        assert radio._transport is None
    finally:
        server.close()


async def _close_preempts_in_flight_command(caplog):
    replies = {**_identify(), "GSI": None}
    server, port, proto = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=8)
    try:
        await radio.start()
        hung = asyncio.create_task(radio.command("GSI", expect_xml=True, timeout=8.0))
        for _ in range(50):
            if radio._pending is not None:
                break
            await asyncio.sleep(0.01)
        assert radio._pending is not None
        with caplog.at_level("INFO", logger="scanhead.radio"):
            await asyncio.wait_for(radio.close(), timeout=3.0)
        assert "PSI,0" in proto.received
        assert any("control goodbye:" in r.message for r in caplog.records)
        with pytest.raises(RadioError):
            await hung
    finally:
        server.close()


def test_radio_close_goodbye_logs_reply(caplog):
    asyncio.run(_close_goodbye_logs_reply(caplog))


def test_radio_close_goodbye_logs_no_reply(caplog):
    asyncio.run(_close_goodbye_logs_no_reply(caplog))


def test_radio_close_preempts_in_flight_command(caplog):
    asyncio.run(_close_preempts_in_flight_command(caplog))


def _radio_debug(caplog):
    return [r.message for r in caplog.records if r.name == "scanhead.radio"]


async def _start_logs_conn_state(caplog):
    server, port, _ = await _serve(_identify())
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        with caplog.at_level("DEBUG", logger="scanhead.radio"):
            await radio.start()
        messages = _radio_debug(caplog)
        assert any(
            "event=start" in message
            and "transport=yes" in message
            and "local=127.0.0.1:" in message
            and f"remote=127.0.0.1:{port}" in message
            for message in messages
        )
    finally:
        await radio.close()
        server.close()


async def _timeout_logs_pending_and_drain(caplog):
    replies = {"MDL": None, "PSI,0": [b"PSI,OK\r"]}
    server, port, _ = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=0.2)
    try:
        with caplog.at_level("DEBUG", logger="scanhead.radio"):
            await radio.start()
            messages = _radio_debug(caplog)
            await radio.close()
        assert any(
            "event=timeout" in message and "pending=MDL" in message and "drain=yes" in message
            for message in messages
        )
        assert any("event=close" in message and "transport=no" in message for message in _radio_debug(caplog))
    finally:
        server.close()


async def _command_debug_logs_name_only(caplog):
    server, port, _ = await _serve(_identify())
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        caplog.clear()
        with caplog.at_level("DEBUG", logger="scanhead.radio"):
            with pytest.raises(RadioError):
                await radio.command("LCR,47.6000,-122.3000,1", expect_xml=False)
        messages = _radio_debug(caplog)
        assert any("event=command" in message and "pending=LCR" in message for message in messages)
        assert all("47.6000" not in message for message in messages)
    finally:
        await radio.close()
        server.close()


async def _start_warns_when_transport_already_open(caplog):
    server, port, _ = await _serve(_identify())
    radio = Radio("127.0.0.1", port, timeout_s=2)
    first = None
    try:
        await radio.start()
        first = radio._transport
        caplog.clear()
        with caplog.at_level("INFO", logger="scanhead.radio"):
            await radio.start()
        assert any(
            "replacing open transport" in r.message and r.levelno >= logging.WARNING for r in caplog.records
        )
        assert first.is_closing() is False
    finally:
        await radio.close()
        if first is not None and not first.is_closing():
            first.close()
        server.close()


async def _watchdog_logs_conn_state(caplog):
    server, port, _ = await _serve(_identify())
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        caplog.clear()
        with caplog.at_level("DEBUG", logger="scanhead.radio"):
            await asyncio.sleep(1.15)
        assert any(
            "event=watchdog" in message and "transport=yes" in message for message in _radio_debug(caplog)
        )
    finally:
        await radio.close()
        server.close()


def test_radio_start_logs_conn_state(caplog):
    asyncio.run(_start_logs_conn_state(caplog))


def test_radio_timeout_logs_pending_and_drain(caplog):
    asyncio.run(_timeout_logs_pending_and_drain(caplog))


def test_radio_command_debug_logs_name_only(caplog):
    asyncio.run(_command_debug_logs_name_only(caplog))


def test_radio_start_warns_when_transport_already_open(caplog):
    asyncio.run(_start_warns_when_transport_already_open(caplog))


def test_radio_watchdog_logs_conn_state(caplog):
    asyncio.run(_watchdog_logs_conn_state(caplog))


def test_psi_renews_only_after_long_quiet():
    """Brief Uniden idle must not poke; reclaim only after a long gap (fewer wedges)."""
    radio = Radio("127.0.0.1", 9)
    now = 1000.0
    radio._psi_retry_at = 0

    radio._last_psi = now - 2.0
    assert radio._should_renew_psi(now) is False

    radio._last_psi = now - 30.0
    assert radio._should_renew_psi(now) is False

    radio._last_psi = now - 89.0
    assert radio._should_renew_psi(now) is False

    radio._last_psi = now - 90.0
    assert radio._should_renew_psi(now) is True

    radio._psi_retry_at = now + 1.0
    assert radio._should_renew_psi(now) is False

    radio._psi_retry_at = 0
    radio._last_psi = 0
    assert radio._should_renew_psi(now) is True


def test_psi_fail_backs_off_instead_of_hammering():
    """After a reclaim timeout, wait ~60s+ — do not retry every 3s (wedges UDP)."""
    radio = Radio("127.0.0.1", 9)
    now = 1000.0
    radio._last_psi = now - 120
    radio._psi_retry_at = 0
    radio._psi_backoff = 3.0
    radio._note_psi_resubscribe_failed(RadioError("timeout waiting for PSI"), now=now)
    assert radio._psi_backoff >= 60.0
    assert radio._psi_retry_at >= now + 60.0
    assert radio._should_renew_psi(now + 3.0) is False
    assert radio._should_renew_psi(now + 59.0) is False
    assert radio._should_renew_psi(radio._psi_retry_at) is True


def test_psi_success_resets_fail_backoff():
    radio = Radio("127.0.0.1", 9)
    now = 1000.0
    radio._note_psi_resubscribe_failed(RadioError("timeout waiting for PSI"), now=now)
    assert radio._psi_backoff >= 60.0
    radio._note_psi_resubscribe_ok(now=now + 120)
    assert radio._psi_backoff == 3.0
    assert radio._psi_retry_at == now + 120 + 3.0


def test_psi_fail_backoff_grows_but_caps():
    radio = Radio("127.0.0.1", 9)
    now = 1000.0
    radio._note_psi_resubscribe_failed(RadioError("timeout"), now=now)
    first = radio._psi_backoff
    radio._note_psi_resubscribe_failed(RadioError("timeout"), now=now + first)
    assert radio._psi_backoff == first * 2
    for _ in range(10):
        radio._note_psi_resubscribe_failed(RadioError("timeout"), now=now)
    assert radio._psi_backoff == 300.0


def test_should_retry_identify_when_model_empty():
    radio = Radio("127.0.0.1", 9)
    now = 1000.0
    radio._identify_retry_at = 0
    radio.model = ""
    assert radio._should_retry_identify(now) is True
    radio._identify_retry_at = now + 1.0
    assert radio._should_retry_identify(now) is False
    radio._identify_retry_at = 0
    radio.model = "BCD536HP"
    assert radio._should_retry_identify(now) is False


async def _watchdog_retries_identify_when_model_empty():
    replies = {**_identify(), "PSI,500": [b"PSI,OK\r"], "PSI,0": [b"PSI,OK\r"]}
    server, port, _ = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        await radio.psi_start(500)
        assert radio.model == "BCD536HP"
        radio.model = ""
        radio.version = ""
        radio._identify_retry_at = 0
        radio._last_psi = time.monotonic()
        radio._psi_retry_at = time.monotonic() + 3600
        await asyncio.sleep(1.2)
        assert radio.model == "BCD536HP"
        assert radio.version
    finally:
        await radio.close()
        server.close()


def test_watchdog_retries_identify_when_model_empty():
    asyncio.run(_watchdog_retries_identify_when_model_empty())


async def _psi_watchdog_skips_brief_quiet(caplog):
    replies = {**_identify(), "PSI,500": [b"PSI,OK\r"], "PSI,0": [b"PSI,OK\r"]}
    server, port, proto = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        await radio.psi_start(500)
        before = list(proto.received)
        radio._last_psi = time.monotonic() - 30.0
        radio._psi_retry_at = 0
        caplog.clear()
        with caplog.at_level("INFO", logger="scanhead.radio"):
            await asyncio.sleep(1.2)
        assert not any("re-subscribing" in r.message for r in caplog.records)
        assert proto.received == before
    finally:
        await radio.close()
        server.close()


def test_psi_watchdog_skips_brief_quiet(caplog):
    asyncio.run(_psi_watchdog_skips_brief_quiet(caplog))


async def _psi_watchdog_resubscribes_after_long_quiet(caplog):
    replies = {**_identify(), "PSI,500": [b"PSI,OK\r"], "PSI,0": [b"PSI,OK\r"]}
    server, port, proto = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=2)
    try:
        await radio.start()
        await radio.psi_start(500)
        radio._last_psi = time.monotonic() - 95.0
        radio._psi_retry_at = 0
        caplog.clear()
        with caplog.at_level("INFO", logger="scanhead.radio"):
            await asyncio.sleep(1.2)
        assert any("re-subscribing" in r.message for r in caplog.records)
        assert proto.received.count("PSI,500") >= 2
    finally:
        await radio.close()
        server.close()


def test_psi_watchdog_resubscribes_after_long_quiet(caplog):
    asyncio.run(_psi_watchdog_resubscribes_after_long_quiet(caplog))


def test_live_psi_skips_drain_after_timeout():
    radio = Radio("127.0.0.1", 9)
    radio._need_drain = True
    radio._last_psi = time.monotonic()
    radio._last_rx = time.monotonic()

    async def _run():
        t0 = time.monotonic()
        await radio._wait_until_quiet()
        assert time.monotonic() - t0 < 0.2
        assert radio._need_drain is False

    asyncio.run(_run())


async def _psi_xml_completes_subscribe_without_ok():
    psi = (
        b'PSI,<XML>,\r<?xml version="1.0" encoding="utf-8"?>\r'
        b'<ScannerInfo Mode="Scan Mode">'
        b'<Property VOL="4" />'
        b"</ScannerInfo>\r"
    )
    replies = {**_identify(), "PSI,500": [psi]}
    server, port, _ = await _serve(replies)
    radio = Radio("127.0.0.1", port, timeout_s=1, psi_interval_ms=500)
    try:
        await radio.start()
        radio._psi_retry_at = time.monotonic() + 3600
        await radio.command("PSI,500", expect_xml=False, timeout=1.0, fail_fast=False)
        assert radio.last_error is None
        assert radio._need_drain is False
        assert radio.psi_age_s() is not None
    finally:
        await radio.close()
        server.close()


def test_psi_xml_completes_subscribe_without_ok():
    asyncio.run(_psi_xml_completes_subscribe_without_ok())


def test_command_waits_out_late_datagrams_after_timeout():
    async def _run():
        loop = asyncio.get_running_loop()

        class LateBurst(asyncio.DatagramProtocol):
            def __init__(self):
                self.transport = None
                self.pong_at = 0.0
                self.last_burst_at = 0.0

            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                cmd = data.decode("ascii").strip().rstrip("\r")
                if cmd == "MDL":
                    self.transport.sendto(b"MDL,BCD536HP\r", addr)
                elif cmd == "VER":
                    self.transport.sendto(b"VER,Version 1.28.14\r", addr)
                elif cmd == "PING":
                    def burst(i, n=4):
                        self.transport.sendto(b"PSI,OK\r", addr)
                        self.last_burst_at = time.monotonic()
                        if i + 1 < n:
                            loop.call_later(0.08, burst, i + 1)

                    loop.call_later(0.2, burst, 0)
                elif cmd == "PONG":
                    self.pong_at = time.monotonic()
                    self.transport.sendto(b"PONG,OK\r", addr)

        transport, protocol = await loop.create_datagram_endpoint(
            LateBurst, local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]
        radio = Radio("127.0.0.1", port, timeout_s=0.15)
        try:
            await radio.start()
            radio._psi_retry_at = time.monotonic() + 3600
            with pytest.raises(RadioError, match="timeout waiting for PING"):
                await radio.command("PING", timeout=0.15, expect_xml=False)
            await radio.command("PONG", timeout=2, expect_xml=False, fail_fast=False)
            assert protocol.last_burst_at > 0
            assert protocol.pong_at >= protocol.last_burst_at + 0.30
        finally:
            await radio.close()
            transport.close()

    asyncio.run(_run())


def test_snapshot_does_not_gsi_when_display_is_cached():
    async def _run():
        gsi = (
            b'GSI,<XML>,\r<?xml version="1.0" encoding="utf-8"?>\r'
            b'<ScannerInfo Mode="Scan Mode">'
            b'<Property VOL="3" />'
            b"</ScannerInfo>\r"
        )
        replies = {**_identify(), "GSI": [gsi]}
        server, port, proto = await _serve(replies)
        radio = Radio("127.0.0.1", port, timeout_s=2)
        try:
            await radio.start()
            radio._psi_retry_at = time.monotonic() + 3600
            await radio.gsi()
            radio._last_psi = time.monotonic() - 30
            before = list(proto.received)
            snap = await radio.snapshot()
            assert snap["property"]["VOL"] == "3"
            assert proto.received == before
        finally:
            await radio.close()
            server.close()

    asyncio.run(_run())


def test_assembler_exported():
    assembler = XmlAssembler()
    frame = split_frame(
        b'GLT,<XML>,\r<?xml version="1.0"?><GLT><FL Name="A"/><Footer No="1" EOT="1"/></GLT>\r'
    )
    merged = assembler.add(frame.xml)
    assert flatten_glt(parse_xml(merged))["items"][0]["Name"] == "A"
