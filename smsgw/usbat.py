"""USB AT and PCM voice channels.

``Transport`` is a tiny interface (write/read) so the AT and voice logic can be
tested without hardware. ``UsbTransport`` implements it with pyusb/libusb by
claiming one vendor-specific interface of the dongle directly in userspace.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from typing import Deque, List, Optional, Protocol

from . import atguard

log = logging.getLogger("smsgw.usb")

_URC_EXACT = {"RING"}
_URC_PREFIXES = (
    "+CLIP:",
    "+CRING:",
    "+CMTI:",
    "+CMT:",
    "NO CARRIER",
    "BUSY",
    "NO ANSWER",
    "NO DIALTONE",
)


def is_urc_line(line: str) -> bool:
    return line in _URC_EXACT or line.startswith(_URC_PREFIXES)


class Transport(Protocol):
    def write(self, data: bytes) -> None: ...

    def read(self, timeout_ms: int) -> bytes:
        """Return available bytes, or b'' on timeout."""

    def close(self) -> None: ...


class UsbError(Exception):
    pass


def usb_port_key(dev) -> str:
    """Stable physical USB port path (survives resets & reboots on the same port)."""
    bus = int(getattr(dev, "bus", 0) or 0)
    ports = getattr(dev, "port_numbers", None)
    if ports:
        return f"{bus}-" + ".".join(str(int(p)) for p in ports)
    addr = int(getattr(dev, "address", 0) or 0)
    return f"{bus}-{addr}"


def list_usb_modems(vid: int, pid: int) -> List[dict]:
    """Enumerate all matching USB modems sorted by physical ``port_path``."""
    try:
        import usb.core

        devs = list(usb.core.find(find_all=True, idVendor=vid, idProduct=pid) or [])
    except Exception:  # noqa: BLE001 - backend missing or no permission
        return []
    out: List[dict] = []
    for dev in devs:
        entry = {
            "vid": f"{vid:04x}",
            "pid": f"{pid:04x}",
            "bus": int(getattr(dev, "bus", 0) or 0),
            "address": int(getattr(dev, "address", 0) or 0),
            "port_path": usb_port_key(dev),
        }
        out.append(entry)
    out.sort(key=lambda d: d["port_path"])
    return out


class UsbOwnershipError(UsbError):
    """Raised when a USB interface is owned by a kernel driver or another process."""


class UsbTransport:
    def __init__(
        self,
        vid: int,
        pid: int,
        iface: int,
        write_timeout_ms: int = 3000,
        port_path: Optional[str] = None,
    ):
        import usb.core
        import usb.util

        self._usb_core = usb.core
        self._usb_util = usb.util
        self._write_timeout_ms = write_timeout_ms
        self.port_path = port_path or ""
        try:
            if port_path:
                dev = None
                for cand in (usb.core.find(find_all=True, idVendor=vid, idProduct=pid) or []):
                    if usb_port_key(cand) == port_path:
                        dev = cand
                        break
            else:
                dev = usb.core.find(idVendor=vid, idProduct=pid)
            if dev is None:
                where = f" at {port_path}" if port_path else ""
                raise UsbError(f"USB device {vid:04x}:{pid:04x}{where} not found")
            self.port_path = usb_port_key(dev)
            cfg = dev.get_active_configuration()
        except UsbError:
            raise
        except (ValueError, usb.core.USBError) as e:  # NoBackendError is a ValueError
            raise UsbError(f"cannot open USB device {vid:04x}:{pid:04x}: {type(e).__name__}") from e
        self._dev = dev
        intf = None
        for candidate in cfg:
            if candidate.bInterfaceNumber == iface and candidate.bAlternateSetting == 0:
                intf = candidate
                break
        if intf is None:
            raise UsbError(f"interface {iface} not present on {vid:04x}:{pid:04x}")
        ep_in = ep_out = None
        for ep in intf:
            if usb.util.endpoint_type(ep.bmAttributes) != usb.util.ENDPOINT_TYPE_BULK:
                continue
            if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN:
                ep_in = ep_in or ep
            else:
                ep_out = ep_out or ep
        if ep_in is None or ep_out is None:
            raise UsbError(f"interface {iface} has no bulk IN/OUT endpoint pair")
        self._iface = iface
        self._ep_in, self._ep_out = ep_in, ep_out
        # Never detach a kernel driver: if something else owns the interface we
        # refuse instead of fighting over it.
        try:
            if dev.is_kernel_driver_active(iface):
                raise UsbOwnershipError(f"interface {iface} is owned by a kernel driver; refusing to detach it")
        except NotImplementedError:
            pass
        try:
            usb.util.claim_interface(dev, iface)
        except usb.core.USBError as e:
            raise UsbOwnershipError(f"cannot claim interface {iface}: {e}") from e
        self._claimed = True
        log.info(
            "claimed interface %d (IN 0x%02x, OUT 0x%02x)",
            iface, ep_in.bEndpointAddress, ep_out.bEndpointAddress,
        )

    def write(self, data: bytes) -> None:
        if not data:
            return
        view = memoryview(data)
        sent = 0
        try:
            while sent < len(view):
                n = self._dev.write(self._ep_out.bEndpointAddress, view[sent:], timeout=self._write_timeout_ms)
                if n is None:
                    # Compatibility with simple test doubles that return None
                    break
                if n <= 0:
                    raise UsbError(f"USB short write: wrote {sent}/{len(view)} bytes")
                sent += int(n)
        except self._usb_core.USBError as e:
            raise UsbError(f"USB write failed: {e}") from e

    def read(self, timeout_ms: int, size: int = 4096) -> bytes:
        # Never pass timeout=0 to libusb (0 means infinite blocking wait).
        safe_timeout = max(1, int(timeout_ms))
        try:
            return bytes(self._dev.read(self._ep_in.bEndpointAddress, size, timeout=safe_timeout))
        except self._usb_core.USBTimeoutError:
            return b""
        except self._usb_core.USBError as e:
            raise UsbError(f"USB read failed: {e}") from e

    def close(self) -> None:
        if getattr(self, "_claimed", False):
            try:
                self._usb_util.release_interface(self._dev, self._iface)
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass
            self._claimed = False
        try:
            self._usb_util.dispose_resources(self._dev)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def reset_device(vid: int, pid: int, port_path: Optional[str] = None) -> bool:
        """Attempt a best-effort USB soft-reset on the specific modem device."""
        try:
            import usb.core
            import usb.util

            if port_path:
                dev = None
                for cand in (usb.core.find(find_all=True, idVendor=vid, idProduct=pid) or []):
                    if usb_port_key(cand) == port_path:
                        dev = cand
                        break
            else:
                dev = usb.core.find(idVendor=vid, idProduct=pid)
            if dev is None:
                return False
            try:
                dev.reset()
                where = f" ({port_path})" if port_path else ""
                log.warning("performed USB soft-reset on %04x:%04x%s", vid, pid, where)
                return True
            finally:
                try:
                    usb.util.dispose_resources(dev)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log.warning("USB soft-reset failed on %04x:%04x: %s", vid, pid, e)
            return False


class AtError(Exception):
    pass


class AtChannel:
    """Line-oriented AT command runner with persistent framing and URC routing.

    All bytes read from the transport flow through a single persistent buffer
    (``self._buf``). Complete lines are parsed without discarding trailing bytes
    after ``OK``, and unsolicited events (``RING``, ``+CLIP:``, ``+CMTI:``,
    ``NO CARRIER``, etc.) are routed into ``self._urc_queue`` so no command or
    SMS submission ever silently swallows an incoming call or notification.
    """

    FINAL_OK = ("OK",)
    FINAL_ERR_PREFIX = ("ERROR", "+CME ERROR", "+CMS ERROR")
    CALL_END_URCS = ("NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE")

    def __init__(
        self,
        transport: Transport,
        allow_delete: bool = False,
        allow_voice: bool = False,
        allow_send_sms: bool = False,
    ):
        self._t = transport
        self._allow_delete = allow_delete
        self._allow_voice = allow_voice
        self._allow_send_sms = allow_send_sms
        self._buf = b""
        self.urc: List[str] = []
        self._urc_queue: Deque[str] = deque(maxlen=200)

    def _record_urc(self, line: str) -> None:
        self.urc.append(line)
        if len(self.urc) > 50:
            del self.urc[:-50]
        self._urc_queue.append(line)

    def _pop_complete_lines(self) -> List[str]:
        out: List[str] = []
        while b"\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n", 1)
            line = raw.decode("ascii", "replace").strip()
            if line:
                out.append(line)
        return out

    def _drain(self, max_reads: int = 16) -> None:
        """Read pending unsolicited lines before issuing a new command (bounded)."""
        for _ in range(max_reads):
            chunk = self._t.read(30)
            if not chunk:
                break
            self._buf += chunk
            for line in self._pop_complete_lines():
                self._record_urc(line)

    def poll_urc(self, timeout_ms: int = 50) -> List[str]:
        """Return queued URCs plus any newly arrived complete URC lines.

        ``timeout_ms <= 0`` performs a queue/buffer-only drain without calling
        the underlying USB transport (avoiding libusb's infinite timeout=0).
        """
        if timeout_ms > 0:
            chunk = self._t.read(timeout_ms)
            if chunk:
                self._buf += chunk
        for line in self._pop_complete_lines():
            self._record_urc(line)
        out = list(self._urc_queue)
        self._urc_queue.clear()
        return out

    def command(self, cmd: str, timeout: float = 8.0) -> List[str]:
        """Send an allow-listed command; return response lines (without echo/OK)."""
        norm = atguard.check(
            cmd,
            allow_delete=self._allow_delete,
            allow_voice=self._allow_voice,
            allow_send_sms=self._allow_send_sms,
        )
        self._drain()
        self._t.write(norm.encode("ascii") + b"\r")
        is_dial_or_call = norm.startswith(("ATD", "ATA", "ATH", "AT+CHUP"))
        deadline = time.monotonic() + timeout
        lines: List[str] = []
        while time.monotonic() < deadline:
            # First process any complete lines already buffered
            pending_lines = self._pop_complete_lines()
            if not pending_lines:
                rem_ms = max(20, min(250, int((deadline - time.monotonic()) * 1000)))
                chunk = self._t.read(rem_ms)
                if not chunk:
                    continue
                self._buf += chunk
                pending_lines = self._pop_complete_lines()
            for idx, line in enumerate(pending_lines):
                if line == norm:
                    continue
                if line in self.FINAL_OK:
                    # Preserve any remaining lines already split from this read as URCs!
                    for trailing in pending_lines[idx + 1:]:
                        self._record_urc(trailing)
                    return lines
                if line.startswith(self.FINAL_ERR_PREFIX):
                    for trailing in pending_lines[idx + 1:]:
                        self._record_urc(trailing)
                    raise AtError(f"{norm.split('=')[0]} -> {line}")
                if line.startswith(self.CALL_END_URCS):
                    self._record_urc(line)
                    if is_dial_or_call:
                        for trailing in pending_lines[idx + 1:]:
                            self._record_urc(trailing)
                        raise AtError(f"{norm.split('=')[0]} -> {line}")
                    continue
                if is_urc_line(line):
                    self._record_urc(line)
                    continue
                lines.append(line)
        raise AtError(f"timeout waiting for response to {norm.split('=')[0]}")

    def send_sms_pdu(self, tpdu_len: int, pdu_hex: str, timeout: float = 30.0) -> str:
        """Send one SMS-SUBMIT PDU via ``AT+CMGS=<tpdu_len>`` + ``<pdu><Ctrl-Z>``."""
        cmd = atguard.check(
            f"AT+CMGS={tpdu_len}",
            allow_delete=self._allow_delete,
            allow_voice=self._allow_voice,
            allow_send_sms=self._allow_send_sms,
        )
        clean_pdu = pdu_hex.strip().upper()
        if not clean_pdu or not all(c in "0123456789ABCDEF" for c in clean_pdu):
            raise AtError("invalid SMS PDU hex")
        self._drain()
        self._t.write(cmd.encode("ascii") + b"\r")

        # Wait for '>' prompt while preserving any URCs that arrive beforehand
        deadline = time.monotonic() + 5.0
        got_prompt = False
        while time.monotonic() < deadline:
            if b">" in self._buf:
                before, after = self._buf.split(b">", 1)
                for raw in before.splitlines():
                    s = raw.decode("ascii", "replace").strip()
                    if s and s != cmd:
                        if s.startswith(self.FINAL_ERR_PREFIX):
                            self._buf = after
                            raise AtError(f"AT+CMGS prompt error: {s}")
                        if is_urc_line(s):
                            self._record_urc(s)
                self._buf = after.lstrip(b" ")
                got_prompt = True
                break
            pending_prompt = self._pop_complete_lines()
            for idx, line in enumerate(pending_prompt):
                if line == cmd:
                    continue
                if line.startswith(self.FINAL_ERR_PREFIX):
                    for trailing in pending_prompt[idx + 1:]:
                        self._record_urc(trailing)
                    raise AtError(f"AT+CMGS prompt error: {line}")
                if is_urc_line(line):
                    self._record_urc(line)
            chunk = self._t.read(150)
            if chunk:
                self._buf += chunk
        if not got_prompt:
            try:
                self._t.write(b"\x1b")
            except Exception:  # noqa: BLE001
                pass
            raise AtError("timeout waiting for AT+CMGS '>' prompt")

        self._t.write(clean_pdu.encode("ascii") + b"\x1a")
        deadline = time.monotonic() + timeout
        mr = ""
        while time.monotonic() < deadline:
            pending_lines = self._pop_complete_lines()
            if not pending_lines:
                rem_ms = max(20, min(250, int((deadline - time.monotonic()) * 1000)))
                chunk = self._t.read(rem_ms)
                if not chunk:
                    continue
                self._buf += chunk
                pending_lines = self._pop_complete_lines()
            for idx, line in enumerate(pending_lines):
                if line == clean_pdu:
                    continue
                if line.startswith("+CMGS:"):
                    mr = line.split(":", 1)[1].strip()
                elif line in self.FINAL_OK:
                    for trailing in pending_lines[idx + 1:]:
                        self._record_urc(trailing)
                    return mr
                elif line.startswith(self.FINAL_ERR_PREFIX):
                    for trailing in pending_lines[idx + 1:]:
                        self._record_urc(trailing)
                    raise AtError(f"AT+CMGS -> {line}")
                elif is_urc_line(line):
                    self._record_urc(line)
        raise AtError("timeout waiting for AT+CMGS confirmation")


class UsbPcmStream:
    """Wrapper around a USB bulk interface (default NMEA iface 1) for 8kHz 16-bit LE PCM.

    Preserves 16-bit sample alignment across odd-length USB reads and uses a
    bounded write timeout suited for real-time voice.
    """

    def __init__(
        self,
        vid: int,
        pid: int,
        iface: int = 1,
        transport_factory=None,
        port_path: Optional[str] = None,
    ):
        self._vid = vid
        self._pid = pid
        self._iface = iface
        self._port_path = port_path
        self._factory = transport_factory
        self._transport: Optional[Transport] = None
        self._carry = b""

    def open(self) -> None:
        if self._transport is None:
            self._carry = b""
            if self._factory is not None:
                self._transport = self._factory()
            else:
                self._transport = UsbTransport(
                    self._vid,
                    self._pid,
                    self._iface,
                    write_timeout_ms=300,
                    port_path=self._port_path,
                )

    def read_pcm(self, timeout_ms: int = 40) -> bytes:
        if self._transport is None:
            return b""
        raw = self._transport.read(timeout_ms)
        if not raw:
            return b""
        data = self._carry + raw
        if len(data) % 2 == 1:
            self._carry = data[-1:]
            data = data[:-1]
        else:
            self._carry = b""
        return data

    def write_pcm(self, data: bytes) -> None:
        if self._transport is not None and data:
            if len(data) % 2 == 1:
                data = data[:-1]
            if data:
                self._transport.write(data)

    def close(self) -> None:
        self._carry = b""
        if self._transport is not None:
            self._transport.close()
            self._transport = None
