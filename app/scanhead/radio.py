"""Async UDP client for one Uniden scanner (port 50536)."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from scanhead import protocol
from scanhead.xmlutil import Frame, XmlAssembler, flatten_glt, flatten_menu, flatten_scanner_info, parse_xml, split_frame

log = logging.getLogger("scanhead.radio")

StatusHandler = Callable[[dict], None]

# Healthy top-up: wait for a long quiet before poking. Brief 2s reclaim (0.0.6/0.0.7)
# kept the display alive but eventually wedged UDP; 90s cuts how often we poke.
_PSI_RENEW_AFTER_S = 90.0
_PSI_RETRY_S = 3.0
# After a reclaim timeout, back off hard. Hammering every 3s wedges UDP until power cycle.
# Keep trying slowly so a scanner-only reboot can heal without restarting ScanHead.
_PSI_FAIL_BACKOFF_S = 60.0
_PSI_FAIL_BACKOFF_MAX_S = 300.0

class RadioError(Exception):
    def __init__(self, message: str, fields: list[str] | None = None):
        super().__init__(message)
        self.fields = fields or []


@dataclass
class _Pending:
    cmd: str
    expect_xml: bool
    future: asyncio.Future
    assembler: XmlAssembler = field(default_factory=XmlAssembler)


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, radio: Radio):
        self.radio = radio

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        self.radio._on_datagram(data, addr)


class Radio:
    def __init__(
        self,
        host: str,
        port: int = protocol.CONTROL_PORT,
        timeout_s: float = 8.0,
        psi_interval_ms: int = 500,
    ):
        self.host = host
        self.port = port
        self.timeout_s = timeout_s
        self.psi_interval_ms = psi_interval_ms
        self.model = ""
        self.version = ""
        self.status: dict = {}
        self._remote = (host, port)
        self._transport: asyncio.DatagramTransport | None = None
        self._lock = asyncio.Lock()
        self._pending: _Pending | None = None
        self._listeners: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_psi = 0.0
        self._last_rx = 0.0
        self._psi_sent_at = 0.0
        self._psi_retry_at = 0.0
        self._identify_retry_at = 0.0
        self._psi_backoff = 3.0
        self._need_drain = False
        self._watchdog: asyncio.Task | None = None
        self.last_error: str | None = None
        self._error_at = 0.0
        self._closed = False

    def _send(self, payload: bytes) -> None:
        if self._transport is None:
            raise RadioError("radio is not connected")
        self._transport.sendto(payload)

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self._transport is not None:
            log.warning("conn event=start replacing open transport %s", self._conn_detail())
        else:
            self._debug_conn("start")
        infos = await self._loop.getaddrinfo(
            self.host,
            self.port,
            family=socket.AF_INET,
            type=socket.SOCK_DGRAM,
        )
        self._remote = infos[0][4]
        transport, _ = await self._loop.create_datagram_endpoint(
            lambda: _Protocol(self),
            remote_addr=self._remote,
        )
        self._transport = transport
        self._debug_conn("start")
        try:
            mdl = await self.command("MDL")
            self.model = mdl.fields[1] if len(mdl.fields) > 1 else ""
            ver = await self.command("VER")
            self.version = ",".join(ver.fields[1:]) if len(ver.fields) > 1 else ""
            log.info("connected to %s (%s) at %s:%s", self.model, self.version, self.host, self.port)
        except Exception:
            log.exception("identify failed")
        self._psi_retry_at = time.monotonic() + self._psi_backoff
        self._ensure_watchdog()

    async def close(self) -> None:
        """Release the Uniden PSI session, then drop the UDP socket.

        Swarm stop-first sends SIGTERM then SIGKILL. Without ``PSI,0`` the radio
        keeps the last control client forever (ICMP still works; new MDL/PSI time out).
        """
        if self._closed:
            return
        self._closed = True

        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None

        pending = self._pending
        if pending is not None and not pending.future.done():
            pending.future.set_exception(RadioError("radio closing"))
        self._debug_conn("close")
        # Let the cancelled command release ``_lock`` before we take it for goodbye.
        await asyncio.sleep(0)

        if self._transport is None:
            log.info("control goodbye: PSI,0 skipped (not connected)")
            self._debug_conn("close")
            return

        try:
            frame = await self.command("PSI,0", expect_xml=False, timeout=2.0, fail_fast=False)
            log.info("control goodbye: PSI,0 sent, reply=%s", ",".join(frame.fields))
        except RadioError as exc:
            if "not connected" in str(exc):
                log.info("control goodbye: PSI,0 skipped (not connected)")
            else:
                log.warning("control goodbye: PSI,0 sent, no reply (%s)", exc)
        except Exception as exc:
            log.warning("control goodbye: PSI,0 sent, no reply (%s)", exc)
        finally:
            if self._transport is not None:
                self._transport.close()
                self._transport = None
            self._debug_conn("close")

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=8)
        self._listeners.add(queue)
        if self.status:
            self._put(queue, self.status)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._listeners.discard(queue)

    def _put(self, queue: asyncio.Queue, item: dict) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def _broadcast(self, status: dict) -> None:
        self.status = status
        for queue in list(self._listeners):
            self._put(queue, status)

    def _set_error(self, message: str) -> None:
        self.last_error = message
        self._error_at = time.monotonic()

    def _clear_error(self) -> None:
        self.last_error = None
        self._error_at = 0.0

    def _fmt_age(self, stamp: float) -> str:
        if not stamp:
            return "never"
        return f"{time.monotonic() - stamp:.1f}s"

    def _conn_detail(self) -> str:
        transport = self._transport
        if transport is None:
            local = "none"
            up = "no"
        else:
            up = "yes"
            sockname = transport.get_extra_info("sockname")
            local = f"{sockname[0]}:{sockname[1]}" if sockname else "unknown"
        remote = self._remote
        remote_s = f"{remote[0]}:{remote[1]}" if remote else "none"
        pending = self._pending.cmd if self._pending is not None else "none"
        watchdog = self._watchdog is not None and not self._watchdog.done()
        return (
            f"transport={up} local={local} remote={remote_s} "
            f"closed={'yes' if self._closed else 'no'} pending={pending} "
            f"lock={'yes' if self._lock.locked() else 'no'} "
            f"drain={'yes' if self._need_drain else 'no'} "
            f"rx_age={self._fmt_age(self._last_rx)} psi_age={self._fmt_age(self._last_psi)} "
            f"listeners={len(self._listeners)} watchdog={'yes' if watchdog else 'no'} "
            f"backoff={self._psi_backoff:.1f} error={self.last_error or 'none'}"
        )

    def _debug_conn(self, event: str) -> None:
        if not log.isEnabledFor(logging.DEBUG):
            return
        log.debug("conn event=%s %s", event, self._conn_detail())

    def _raise_if_recent_error(self, min_age_s: float = 2.0) -> None:
        if not self.last_error:
            return
        if (time.monotonic() - self._error_at) < min_age_s:
            raise RadioError(self.last_error)

    def _on_datagram(self, data: bytes, addr) -> None:  # noqa: ANN001
        self._last_rx = time.monotonic()
        try:
            frame = split_frame(data)
        except Exception:
            log.exception("bad datagram from %s", addr)
            return
        pending = self._pending
        if frame.cmd == "PSI" and frame.is_xml:
            self._accept_psi(frame)
            if (
                pending is not None
                and pending.cmd == "PSI"
                and not pending.expect_xml
                and not pending.future.done()
            ):
                pending.future.set_result(split_frame("PSI,OK"))
            return
        if pending is None or frame.cmd != pending.cmd:
            if frame.cmd != "PSI":
                log.debug("unsolicited %s from %s: %s", frame.cmd, addr, frame.fields[:4])
            return
        if pending.expect_xml and frame.is_xml:
            try:
                merged = pending.assembler.add(frame.xml)
            except ValueError as exc:
                if not pending.future.done():
                    pending.future.set_exception(RadioError(str(exc), frame.fields))
                return
            if merged is not None and not pending.future.done():
                pending.future.set_result(split_frame(f"{frame.cmd},<XML>,\n{merged}"))
            return
        if not frame.is_xml:
            self._finish(pending, frame)

    def _finish(self, pending: _Pending, frame: Frame) -> None:
        if pending.future.done():
            return
        if frame.err:
            pending.future.set_exception(RadioError(",".join(frame.fields), frame.fields))
            return
        pending.future.set_result(frame)

    def _accept_psi(self, frame: Frame) -> None:
        try:
            root = parse_xml(frame.xml)
            status = flatten_scanner_info(root)
            status["source"] = "PSI"
            protocol.attach_target(status)
            self._last_psi = time.monotonic()
            self._clear_error()
            # Spontaneous frames mean UDP is alive again (e.g. after scanner reboot).
            self._psi_backoff = _PSI_RETRY_S
            self._broadcast(status)
        except Exception:
            log.exception("PSI parse failed")

    async def command(
        self,
        cmd: str,
        timeout: float | None = None,
        expect_xml: bool | None = None,
        fail_fast: bool = True,
    ) -> Frame:
        name = cmd.split(",", 1)[0]
        if expect_xml is None:
            expect_xml = name in {"GSI", "GLT", "MSI", "AST"}
        wait = timeout if timeout is not None else self.timeout_s
        async with self._lock:
            await self._wait_until_quiet()
            if fail_fast:
                age = self.psi_age_s()
                if age is None or age >= 2.0:
                    self._raise_if_recent_error()
            if self._transport is None:
                self._debug_conn("not-connected")
                raise RadioError("radio is not connected")
            loop = self._loop or asyncio.get_running_loop()
            future: asyncio.Future = loop.create_future()
            pending = _Pending(cmd=name, expect_xml=expect_xml, future=future)
            self._pending = pending
            try:
                self._debug_conn("command")
                payload = cmd if cmd.endswith("\r") else f"{cmd}\r"
                self._send(payload.encode("ascii", errors="strict"))
                result = await asyncio.wait_for(future, wait)
                self._clear_error()
                return result
            except TimeoutError as exc:
                err = RadioError(f"timeout waiting for {name}")
                self._set_error(str(err))
                # The scanner is still emitting the previous reply. Another
                # command here locks its network task until power cycle.
                self._need_drain = True
                self._debug_conn("timeout")
                raise err from exc
            finally:
                self._pending = None

    async def _wait_until_quiet(self) -> None:
        """After a timeout, wait until the scanner stops sending before the next command.

        ponytail: gives up after 5s. A radio that keeps streaming longer than that
        can still be interrupted; raise the cap if a long GLT still wedges it.
        """
        if not self._need_drain:
            return
        if self._last_psi and (time.monotonic() - self._last_psi) < 2.0:
            self._need_drain = False
            return
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            idle = 999.0 if not self._last_rx else time.monotonic() - self._last_rx
            if idle >= 0.35:
                break
            await asyncio.sleep(0.05)
        self._need_drain = False

    def _should_renew_psi(self, now: float | None = None) -> bool:
        """True when PSI has been quiet long enough to top up the subscribe.

        Long quiet only — brief Uniden idle must not trigger a poke. Failures
        park via ``_psi_retry_at`` (see ``_note_psi_resubscribe_failed``).
        """
        now = time.monotonic() if now is None else now
        if now < self._psi_retry_at:
            return False
        age = None if not self._last_psi else now - self._last_psi
        if age is not None and age < _PSI_RENEW_AFTER_S:
            return False
        return True

    def _note_psi_resubscribe_ok(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._psi_backoff = _PSI_RETRY_S
        self._psi_retry_at = now + _PSI_RETRY_S

    def _note_psi_resubscribe_failed(self, exc: BaseException, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self._psi_backoff < _PSI_FAIL_BACKOFF_S:
            self._psi_backoff = _PSI_FAIL_BACKOFF_S
        else:
            self._psi_backoff = min(self._psi_backoff * 2, _PSI_FAIL_BACKOFF_MAX_S)
        self._psi_retry_at = now + self._psi_backoff
        self._identify_retry_at = max(self._identify_retry_at, self._psi_retry_at)
        log.warning(
            "PSI re-subscribe failed: %s; next try in %.0fs",
            exc,
            self._psi_backoff,
        )

    def _should_retry_identify(self, now: float | None = None) -> bool:
        """True when boot MDL/VER never stuck and it is time to try again."""
        if self.model:
            return False
        now = time.monotonic() if now is None else now
        return now >= self._identify_retry_at

    async def identify(self) -> dict:
        mdl = await self.command("MDL")
        ver = await self.command("VER")
        self.model = mdl.fields[1] if len(mdl.fields) > 1 else self.model
        self.version = ",".join(ver.fields[1:]) if len(ver.fields) > 1 else self.version
        return {"model": self.model, "version": self.version}

    async def psi_start(self, interval_ms: int | None = None) -> None:
        if interval_ms is not None:
            self.psi_interval_ms = interval_ms
        await self.command(f"PSI,{self.psi_interval_ms}", expect_xml=False)
        now = time.monotonic()
        self._psi_sent_at = now
        self._psi_backoff = 3.0
        self._psi_retry_at = now + self._psi_backoff
        self._ensure_watchdog()

    async def psi_stop(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        if self._closed or self._transport is None:
            return
        await self.command("PSI,0", expect_xml=False, timeout=2.0, fail_fast=False)

    def psi_age_s(self) -> float | None:
        if not self._last_psi:
            return None
        return time.monotonic() - self._last_psi

    def _ensure_watchdog(self) -> None:
        loop = self._loop or asyncio.get_running_loop()
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = loop.create_task(self._psi_watchdog(), name="psi-watchdog")

    async def _psi_watchdog(self) -> None:
        """Top up PSI after brief quiet; back off hard after timeouts."""
        while True:
            await asyncio.sleep(1.0)
            if self._transport is None:
                return
            self._debug_conn("watchdog")
            if self._should_retry_identify():
                now = time.monotonic()
                try:
                    await self.identify()
                    self._identify_retry_at = now + _PSI_RETRY_S
                    log.info("identified %s (%s) after retry", self.model, self.version)
                except Exception as exc:
                    delay = max(self._psi_backoff, _PSI_FAIL_BACKOFF_S)
                    self._identify_retry_at = now + delay
                    log.warning("identify retry failed: %s; next try in %.0fs", exc, delay)
            if not self._should_renew_psi():
                continue
            age = self.psi_age_s()
            log.info(
                "PSI stale (%s), re-subscribing",
                "never" if age is None else f"{age:.1f}s",
            )
            try:
                await self.command(
                    f"PSI,{self.psi_interval_ms}",
                    expect_xml=False,
                    timeout=2.0,
                    fail_fast=False,
                )
                self._note_psi_resubscribe_ok()
            except Exception as exc:
                self._note_psi_resubscribe_failed(exc)

    async def snapshot(self, force: bool = False) -> dict:
        # Do not GSI on every idle poll. That is a second full XML dump and
        # can wedge the radio the same way PSI reclaim did.
        if not force and self.status:
            return self.status
        if not self.status:
            self._raise_if_recent_error()
        try:
            return await self.gsi()
        except RadioError:
            if self.status:
                return self.status
            raise

    async def gsi(self) -> dict:
        frame = await self.command("GSI")
        root = parse_xml(frame.xml) if frame.is_xml else parse_xml(frame.raw)
        status = flatten_scanner_info(root)
        status["source"] = "GSI"
        protocol.attach_target(status)
        self._broadcast(status)
        return status

    async def glt(self, kind: str, parent: str | None = None, timeout: float = 15.0) -> dict:
        kind = kind.upper()
        if kind not in protocol.GLT_KINDS:
            raise RadioError(f"unknown GLT kind {kind}")
        if kind in protocol.GLT_NEEDS_PARENT:
            if parent is None or parent == "":
                raise RadioError(f"GLT,{kind} needs a parent index")
            cmd = protocol.csv_cmd("GLT", kind, parent)
        else:
            cmd = protocol.csv_cmd("GLT", kind)
        frame = await self.command(cmd, timeout=timeout, expect_xml=True)
        return flatten_glt(parse_xml(frame.xml))

    async def key(self, code: str, mode: str = "P") -> list[str]:
        mode = mode.upper()
        if mode not in protocol.KEY_MODES:
            raise RadioError(f"bad key mode {mode}")
        if not code:
            raise RadioError("missing key code")
        frame = await self.command(protocol.csv_cmd("KEY", code, mode), expect_xml=False)
        return frame.fields

    async def vol(self, level: int | None = None) -> int:
        return await self._level("VOL", level)

    async def sql(self, level: int | None = None) -> int:
        return await self._level("SQL", level)

    async def _level(self, cmd: str, level: int | None) -> int:
        if level is None:
            frame = await self.command(cmd, expect_xml=False)
        else:
            frame = await self.command(protocol.csv_cmd(cmd, level), expect_xml=False)
        if len(frame.fields) < 2 or frame.fields[1] in {"OK", "ERR", "NG"}:
            frame = await self.command(cmd, expect_xml=False)
        return int(frame.fields[1])

    async def hold(self, target: protocol.Target | None = None) -> list[str]:
        target = target or protocol.target_from_status(self.status)
        if target is None:
            raise RadioError("no hold target in current status")
        frame = await self.command(protocol.csv_cmd("HLD", target.tkw, target.xxx1, target.xxx2), expect_xml=False)
        return frame.fields

    async def next(self, target: protocol.Target | None = None, count: int = 1) -> list[str]:
        target = target or protocol.target_from_status(self.status)
        if target is None:
            raise RadioError("no next target in current status")
        frame = await self.command(
            protocol.csv_cmd("NXT", target.tkw, target.xxx1, target.xxx2, count),
            expect_xml=False,
        )
        return frame.fields

    async def prev(self, target: protocol.Target | None = None, count: int = 1) -> list[str]:
        target = target or protocol.target_from_status(self.status)
        if target is None:
            raise RadioError("no prev target in current status")
        frame = await self.command(
            protocol.csv_cmd("PRV", target.tkw, target.xxx1, target.xxx2, count),
            expect_xml=False,
        )
        return frame.fields

    async def avoid(self, status: int, target: protocol.Target | None = None) -> list[str]:
        if status not in (
            protocol.AVOID_PERMANENT,
            protocol.AVOID_TEMPORARY,
            protocol.AVOID_STOP,
        ):
            raise RadioError("avoid status must be 1, 2, or 3")
        target = target or protocol.target_from_status(self.status)
        if target is None:
            raise RadioError("no avoid target in current status")
        frame = await self.command(
            protocol.csv_cmd("AVD", target.tkw, target.xxx1, target.xxx2, status),
            expect_xml=False,
        )
        return frame.fields

    async def quick_keys(self, kind: str, *prefix: object, values: list[int] | None = None) -> list[str]:
        kind = kind.upper()
        if kind not in {"FQK", "SQK", "DQK"}:
            raise RadioError("quick keys kind must be FQK, SQK, or DQK")
        parts: list[object] = [kind, *prefix]
        if values is not None:
            if len(values) != 100:
                raise RadioError("quick key arrays must have 100 entries")
            parts.extend(values)
        frame = await self.command(protocol.csv_cmd(*parts), expect_xml=False)
        return frame.fields

    async def jump_number_tag(self, fl_tag: int, sys_tag: int, chan_tag: int) -> list[str]:
        frame = await self.command(protocol.csv_cmd("JNT", fl_tag, sys_tag, chan_tag), expect_xml=False)
        return frame.fields

    async def jump_mode(self, mode: str, index: str = "") -> list[str]:
        mode = mode.upper()
        if mode not in protocol.JUMP_MODES:
            raise RadioError(f"unknown jump mode {mode}")
        frame = await self.command(protocol.csv_cmd("JPM", mode, index), expect_xml=False)
        return frame.fields

    async def menu_enter(self, menu_id: str, index: str = "") -> list[str]:
        menu_id = menu_id.upper()
        frame = await self.command(protocol.csv_cmd("MNU", menu_id, index), expect_xml=False)
        return frame.fields

    async def menu_status(self) -> dict:
        frame = await self.command("MSI", expect_xml=True)
        return flatten_menu(parse_xml(frame.xml))

    async def menu_set(self, value: str) -> list[str]:
        frame = await self.command(protocol.csv_cmd("MSV", "", protocol.msv_value(value)), expect_xml=False)
        return frame.fields

    async def menu_back(self, level: str = "") -> list[str]:
        frame = await self.command(protocol.csv_cmd("MSB", "", level), expect_xml=False)
        return frame.fields

    async def record(self, start: bool | None = None) -> list[str]:
        if start is None:
            frame = await self.command("URC", expect_xml=False)
        else:
            frame = await self.command(protocol.csv_cmd("URC", 1 if start else 0), expect_xml=False)
        return frame.fields

    async def clock(self, fields: list[str] | None = None) -> list[str]:
        if fields is None:
            frame = await self.command("DTM", expect_xml=False)
        else:
            frame = await self.command(protocol.csv_cmd("DTM", *fields), expect_xml=False)
        return frame.fields

    async def location(self, lat: str | None = None, lon: str | None = None, rng: str | None = None) -> list[str]:
        if lat is None:
            frame = await self.command("LCR", expect_xml=False)
        else:
            frame = await self.command(protocol.csv_cmd("LCR", lat, lon, rng), expect_xml=False)
        return frame.fields

    async def service_types(self, values: list[str] | None = None) -> list[str]:
        if values is None:
            frame = await self.command("SVC", expect_xml=False)
        else:
            frame = await self.command(protocol.csv_cmd("SVC", *values), expect_xml=False)
        return frame.fields
