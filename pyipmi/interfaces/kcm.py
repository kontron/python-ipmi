# Copyright (c) 2026  Kontron Europe GmbH
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301 USA

"""Interface for the IPMB channels of a KCM.

The KCM is connected to both IPMB buses of a chassis, IPMB-A on channel 0
and IPMB-B on channel 1, and to the host over a serial port, which needs the
pyserial package. :class:`Kcm` is the interface for one channel of the KCM,
or for both channels as redundant IPMB-A and IPMB-B (``channel='ab'``),
:class:`KcmDevice` the serial connection shared by the channels.

Example:
    Get the device ID of the IPMC at 0x82 on IPMB-B::

        interface = pyipmi.interfaces.create_interface(
            'kcm', slave_address=0x20, port='/dev/ttyUSB0', channel=1)
        ipmi = pyipmi.create_connection(interface)
        ipmi.target = pyipmi.Target(ipmb_address=0x82)
        with ipmi:
            print(ipmi.get_device_id())

    Use both IPMBs, as needed by VITA 46.11: the messages are sent
    alternately on IPMB-A and IPMB-B::

        interface = pyipmi.interfaces.create_interface(
            'kcm', slave_address=0x20, port='/dev/ttyUSB0', channel='ab')

    Simulate a failed IPMB-B, the IPMC's messages on it are not
    acknowledged::

        interface.disable_channel(1)
"""

from __future__ import annotations

import functools
import logging
import queue
import struct
import threading
import time
from collections import deque
from typing import Any
from collections.abc import Callable

from .ipmb import IpmbInterface
from .router import MessageRouter

logger = logging.getLogger(__name__)

try:
    import serial
except ImportError:
    serial = None

STX = 0x02
ETX = 0x03

# host to device
CMD_GET_BRIDGE_INFO = 0
CMD_SEND_MESSAGE = 1
CMD_CONFIGURE_I2C_CHANNEL = 2
CMD_GET_STATUS_INFO = 3

# device to host, the ids have another meaning than from host to device
RSP_GET_BRIDGE_INFO = 4
RSP_STATUS = 5
EVT_RECEIVED_I2C_MESSAGE = 6
RSP_STATUS_INFO = 7

# a frame carries at most 127 bytes: cmd, payload and CRC
MAX_FRAME_LEN = 127

# the channel value of an interface that uses both IPMBs
CHANNEL_AB = 'ab'

# the oldest firmware with a known layout of the status reply, 1.6 and 1.7
# use the same one
MIN_FIRMWARE_VERSION = 0x0106

# the own address of a disabled channel, so that the KCM acknowledges no
# message on it: 7-bit 7Fh, reserved by the I2C specification, so no device
# of an IPMB uses it
DISABLED_SLAVE_ADDRESS = 0xfe

# the number of received messages that are recorded with their channel
MAX_RECEIVED_CHANNELS = 1024


def crc8(data: bytes) -> int:
    """Return the CRC-8 of the KCM protocol.

    Polynomial 0x97, initial value 0xff, no reflection and no final XOR.

    Args:
        data: The binary frame, the command id and the payload.

    Returns:
        The CRC.
    """
    crc = 0xff
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x97) & 0xff
            else:
                crc = (crc << 1) & 0xff
    return crc


def encode_frame(cmd: int, payload: bytes) -> bytes:
    """Encode a frame for the serial line.

    Args:
        cmd: The command id.
        payload: The payload, starting with the sequence number.

    Returns:
        The frame: STX, the hex encoded command, payload and CRC, ETX.
    """
    data = bytes((cmd,)) + payload
    data += bytes((crc8(data),))
    return bytes((STX,)) + data.hex().upper().encode() + bytes((ETX,))


def decode_frame(body: bytes) -> tuple[int, bytes] | None:
    """Decode the hex body of a frame received between STX and ETX.

    Args:
        body: The hex encoded command, payload and CRC.

    Returns:
        The command id and the payload, or None if the frame is invalid.
    """
    try:
        data = bytes.fromhex(body.decode('ascii'))
    except ValueError:
        return None
    if len(data) < 2 or crc8(data[:-1]) != data[-1]:
        return None
    return data[0], data[1:-1]


class KcmError(IOError):
    """The KCM failed or did not reply."""


class KcmDevice:
    """Connection to the serial port of a KCM.

    Both channels of a KCM share one serial port, so the interfaces of
    the channels share one device (see `acquire()`). A receive thread reads
    all frames from the KCM: replies are passed to the waiting
    `command()` by their sequence number, received IPMB messages to the
    listener of their channel.
    """

    _devices: dict[str, KcmDevice] = {}
    _devices_lock = threading.Lock()

    def __init__(self, port: str, baudrate: int = 115200,
                 cmd_timeout: float = 1.0) -> None:
        """Initialize the device, it is opened by :meth:`open`.

        Args:
            port: The serial port, a device path or a pyserial URL.
            baudrate: The baud rate of the serial port.
            cmd_timeout: The time to wait for the reply to a command in
                seconds.
        """
        self.port = port
        self.baudrate = baudrate
        self.cmd_timeout = cmd_timeout
        self.firmware_version: int | None = None
        self.channel_config: dict[int, tuple[int, int]] = {}
        self._ser: Any = None
        self._rx_buf = bytearray()
        self._seq = 0
        self._replies: dict[int, queue.Queue] = {}
        self._replies_lock = threading.Lock()
        self._listeners: dict[int, Callable[[bytes], None]] = {}
        self._listeners_lock = threading.Lock()
        self._reader: threading.Thread | None = None
        self._stop = threading.Event()
        self._users = 0

    @classmethod
    def acquire(cls, port: str, baudrate: int = 115200) -> KcmDevice:
        """Return the open device of the port, open it on first use.

        Args:
            port: The serial port, a device path or a pyserial URL.
            baudrate: The baud rate of the serial port, used when the
                device is opened.

        Returns:
            The device, release it with :meth:`release`.
        """
        with cls._devices_lock:
            device = cls._devices.get(port)
            if device is None:
                device = cls(port, baudrate)
                device.open()
                cls._devices[port] = device
            device._users += 1
            return device

    def release(self) -> None:
        """Release a device returned by `acquire()`, close it on last use."""
        with self._devices_lock:
            self._users -= 1
            if self._users > 0:
                return
            if self._devices.get(self.port) is self:
                del self._devices[self.port]
        self.close()

    def open(self) -> None:
        """Open the serial port and start the receive thread.

        The firmware version of the KCM is read and stored in
        :attr:`firmware_version`, the own address and the I2C bit rate of
        each channel in :attr:`channel_config`.

        Raises:
            RuntimeError: The pyserial package is not installed.
            KcmError: The KCM did not reply or its firmware
                is too old.
        """
        if serial is None:
            raise RuntimeError('No pyserial module found. You can not '
                               'use this interface.')

        self._ser = serial.serial_for_url(self.port, baudrate=self.baudrate,
                                          timeout=0.05)
        self._rx_buf = bytearray()
        self._stop.clear()
        self._reader = threading.Thread(target=self._read_loop,
                                        name='kcm-rx',
                                        daemon=True)
        self._reader.start()

        try:
            reply = self.command(CMD_GET_BRIDGE_INFO, b'',
                                 RSP_GET_BRIDGE_INFO)
            if len(reply) < 2:
                raise KcmError('invalid KCM info reply')
            (version,) = struct.unpack_from('<H', reply)
            if version < MIN_FIRMWARE_VERSION:
                raise KcmError(
                    f'KCM firmware {version >> 8:d}.{version & 0xff:d}, '
                    f'interface needs {MIN_FIRMWARE_VERSION >> 8:d}.'
                    f'{MIN_FIRMWARE_VERSION & 0xff:d}')
        except Exception:
            self.close()
            raise

        self.firmware_version = version
        self.channel_config = {}
        for offset in range(2, len(reply) - 5, 6):
            channel, address, speed = struct.unpack_from('<BBI', reply,
                                                         offset)
            self.channel_config[channel] = (address, speed)
        logger.debug('KCM firmware %d.%d on %s',
                     version >> 8, version & 0xff, self.port)

    def close(self) -> None:
        """Stop the receive thread and close the serial port."""
        self._stop.set()
        if self._reader is not None:
            cancel_read = getattr(self._ser, 'cancel_read', None)
            if cancel_read is not None:
                cancel_read()
            self._reader.join()
            self._reader = None
        if self._ser is not None:
            self._ser.close()
            self._ser = None

    def add_listener(self, channel: int,
                     listener: Callable[[bytes], None]) -> None:
        """Pass IPMB messages received on the channel to the listener.

        The listener is called in the receive thread and must not block.

        Args:
            channel: The channel number.
            listener: The listener, called with the message.

        Raises:
            KcmError: The channel already has a listener.
        """
        with self._listeners_lock:
            if channel in self._listeners:
                raise KcmError(
                    f'channel {channel:d} is already in use')
            self._listeners[channel] = listener

    def remove_listener(self, channel: int) -> None:
        """Remove the listener of the channel, if there is one.

        Args:
            channel: The channel number.
        """
        with self._listeners_lock:
            self._listeners.pop(channel, None)

    def has_listener(self, channel: int) -> bool:
        """Check if the channel has a listener.

        Args:
            channel: The channel number.

        Returns:
            True if the channel has a listener.
        """
        return channel in self._listeners

    def disable_unused_channels(self) -> None:
        """Disable the channels that no interface uses.

        The KCM keeps the configuration of a channel when the serial port
        is closed, so a channel configured by an earlier user still
        acknowledges the messages to its own address, which nobody then
        receives. The own address of each channel without a listener is
        set to `DISABLED_SLAVE_ADDRESS`, its I2C bit rate is kept.

        Raises:
            KcmError: The KCM failed to configure a channel.
        """
        # the listeners lock is held, so an interface claiming a channel
        # meanwhile configures it only after it was disabled here; the
        # receive thread does not take it
        with self._listeners_lock:
            for channel, (address, speed) in sorted(
                    self.channel_config.items()):
                if channel in self._listeners:
                    continue
                if address == DISABLED_SLAVE_ADDRESS:
                    continue
                reply = self.command(
                    CMD_CONFIGURE_I2C_CHANNEL,
                    struct.pack('<BBI', channel, DISABLED_SLAVE_ADDRESS,
                                speed),
                    RSP_STATUS)
                if len(reply) < 2 or reply[0] != 1:
                    raise KcmError(f'KCM channel {channel:d} not disabled')
                self.channel_config[channel] = (DISABLED_SLAVE_ADDRESS,
                                                speed)
                logger.debug('KCM channel %d is not used, disabled',
                             channel)

    def _next_seq(self) -> int:
        with self._replies_lock:
            self._seq = (self._seq + 1) & 0xffff
            return self._seq

    def command(self, cmd: int, data: bytes, reply_cmd: int) -> bytes:
        """Send a command to the KCM and return its reply.

        Args:
            cmd: The command id.
            data: The payload after the sequence number.
            reply_cmd: The command id of the expected reply.

        Returns:
            The payload of the reply after the sequence number.

        Raises:
            KcmError: The device is not open, the frame is too long, or
                no reply within the command timeout.
        """
        port = self._ser
        if port is None:
            raise KcmError('KCM is not open')
        seq = self._next_seq()
        payload = struct.pack('<H', seq) + data
        if len(payload) + 2 > MAX_FRAME_LEN:
            # the receive buffer of the KCM would overflow
            raise KcmError(
                f'frame too long ({len(payload) + 2:d} bytes)')

        replies: queue.Queue = queue.Queue()
        with self._replies_lock:
            self._replies[seq] = replies
        try:
            frame = encode_frame(cmd, payload)
            logger.debug('KCM TX %s', frame[1:-1].decode())
            port.write(frame)

            deadline = time.monotonic() + self.cmd_timeout
            while True:
                timeout = max(0.0, deadline - time.monotonic())
                try:
                    rsp_cmd, rsp_data = replies.get(timeout=timeout)
                except queue.Empty:
                    raise KcmError('no reply from KCM') from None
                if rsp_cmd == reply_cmd:
                    return rsp_data
                logger.debug('KCM unexpected reply %d to %d',
                             rsp_cmd, cmd)
        finally:
            with self._replies_lock:
                del self._replies[seq]

    def _read_frame(self) -> tuple[int, bytes] | None:
        """Return the next valid frame or None if none is read."""
        while True:
            end = self._rx_buf.find(ETX)
            if end < 0:
                # bytes outside of a frame are ignored
                start = self._rx_buf.rfind(STX)
                if start < 0:
                    self._rx_buf.clear()
                else:
                    del self._rx_buf[:start]
                data = self._ser.read(self._ser.in_waiting or 1)
                if not data:
                    return None
                self._rx_buf += data
                continue

            # an STX inside a frame restarts the frame, so the frame starts
            # at the last STX before the ETX
            start = self._rx_buf.rfind(STX, 0, end)
            if start < 0:
                del self._rx_buf[:end + 1]
                continue
            body = bytes(self._rx_buf[start + 1:end])
            del self._rx_buf[:end + 1]
            logger.debug('KCM RX %s', body.decode(errors='replace'))
            frame = decode_frame(body)
            if frame is not None:
                return frame

    def _read_loop(self) -> None:
        while not self._stop.is_set():
            try:
                frame = self._read_frame()
            except Exception as e:
                if not self._stop.is_set():
                    logger.error('KCM receive failed: %s', e)
                return

            if frame is None:
                continue
            cmd, payload = frame
            if len(payload) < 2:
                continue
            if cmd == EVT_RECEIVED_I2C_MESSAGE:
                self._dispatch(payload[2:])
                continue
            (seq,) = struct.unpack_from('<H', payload)
            with self._replies_lock:
                replies = self._replies.get(seq)
            if replies is not None:
                replies.put((cmd, payload[2:]))

    def _dispatch(self, data: bytes) -> None:
        if not data:
            return
        listener = self._listeners.get(data[0])
        if listener is None:
            return
        try:
            listener(data[1:])
        except Exception:
            logger.exception('KCM rx listener failed')


class Kcm(IpmbInterface):
    """This interface uses one IPMB channel of the KCM, or both.

    Channel 0 is IPMB-A, channel 1 IPMB-B. An interface for the other
    channel of the same KCM can be opened at the same time; they share
    the serial port.

    With the channel ``'ab'`` the interface uses both channels as the
    redundant IPMB-A and IPMB-B of VITA 46.11: the messages, requests and
    responses, are sent alternately on IPMB-A and IPMB-B. If the KCM fails
    to send a message on one IPMB, e.g. it is not acknowledged, it is sent
    on the other one. Messages are received on both IPMBs, so a response
    is accepted on either of them.

    A channel can be disabled, e.g. to simulate a failed IPMB: nothing is
    sent on it and the KCM acknowledges no message on it, so the sender
    sees a failed transmission (see `disable_channel()`). The channel of
    each received message is recorded (see `received_channels()`), so a
    test can check on which IPMB the responses arrive.

    Incoming requests are ignored by default. To answer them, e.g. to
    acknowledge the Platform Event Messages of the IPMCs, set a
    `MessageRouter` with registered handlers.
    """

    NAME = 'kcm'

    def __init__(self, slave_address: int = 0x20,
                 port: str = '/dev/ttyUSB0', channel: int | str = 0,
                 baudrate: int = 115200, i2c_speed: int = 100000,
                 router: MessageRouter | None = None) -> None:
        """Initialize the interface.

        Args:
            slave_address: The own IPMB address, set on the channels of the
                KCM when the interface is opened.
            port: The serial port of the KCM, a device path or a
                pyserial URL.
            channel: The channel of the KCM, 0 for IPMB-A and 1 for
                IPMB-B, or ``'ab'`` for both, used alternately.
            baudrate: The baud rate of the serial port.
            i2c_speed: The I2C bit rate of the channels in Hz.
            router: The router of the received messages, see
                :class:`~pyipmi.interfaces.ipmb.IpmbInterface`.

        Raises:
            RuntimeError: The pyserial package is not installed.
            ValueError: The channel is invalid.
        """
        if serial is None:
            raise RuntimeError('No pyserial module found. You can not '
                               'use this interface.')

        self.channels: tuple[int, ...]
        if channel == CHANNEL_AB:
            self.channels = (0, 1)
        elif isinstance(channel, int) and channel >= 0:
            self.channels = (channel,)
        else:
            raise ValueError(f'invalid KCM channel {channel!r}')

        super().__init__(slave_address, router)
        self.port = port
        self.channel = channel
        self.baudrate = baudrate
        self.i2c_speed = i2c_speed
        self._device: KcmDevice | None = None
        self._next_channel = 0
        self._next_channel_lock = threading.Lock()
        self._disabled: set[int] = set()
        self._speeds = dict.fromkeys(self.channels, i2c_speed)
        self._received: deque[tuple[int, bytes]] = deque(
            maxlen=MAX_RECEIVED_CHANNELS)
        self._received_lock = threading.Lock()

    def open(self) -> None:
        """Open the KCM and configure the channels.

        The channels of the KCM that no interface uses are disabled (see
        `KcmDevice.disable_unused_channels()`), so that the KCM does not
        acknowledge messages that nobody receives, e.g. on channel 1
        (IPMB-B), still configured by an earlier user of both channels,
        when only channel 0 (IPMB-A) is used.

        Raises:
            KcmError: The KCM failed, or a channel is
                already used by another interface.
        """
        device = KcmDevice.acquire(self.port, self.baudrate)
        claimed: list[int] = []
        try:
            # claim the channels first, so the configuration of a channel
            # used by another interface is not changed
            for channel in self.channels:
                device.add_listener(channel, functools.partial(
                    self._receive_channel_frame, channel))
                claimed.append(channel)
            for channel in self.channels:
                self._configure(device, channel)
            device.disable_unused_channels()
        except Exception:
            for channel in claimed:
                device.remove_listener(channel)
            device.release()
            raise
        self._device = device

    def close(self) -> None:
        """Release the KCM, it is closed if no other channel uses it.

        A disabled channel is enabled again first, so the KCM does not
        keep ignoring the messages on it.
        """
        if self._device is not None:
            for channel in sorted(self._disabled):
                try:
                    self.enable_channel(channel)
                except KcmError as e:
                    logger.warning('KCM channel %d not enabled again: %s',
                                   channel, e)
            for channel in self.channels:
                self._device.remove_listener(channel)
            self._device.release()
            self._device = None
        super().close()

    def _configure(self, device: KcmDevice, channel: int) -> None:
        """Set the own address and the I2C bit rate of the channel.

        The own address is `DISABLED_SLAVE_ADDRESS` if the channel is
        disabled.
        """
        address = (DISABLED_SLAVE_ADDRESS if channel in self._disabled
                   else self.slave_address)
        speed = self._speeds[channel]
        self._check_status(device.command(
            CMD_CONFIGURE_I2C_CHANNEL,
            struct.pack('<BBI', channel, address, speed),
            RSP_STATUS))
        device.channel_config[channel] = (address, speed)

    def _check_channel(self, channel: int) -> None:
        if channel not in self.channels:
            raise ValueError(f'channel {channel!r} is not used by the '
                             f'interface, it uses {self.channels}')

    def get_i2c_speed(self, channel: int) -> int:
        """Return the I2C bit rate of a channel.

        Args:
            channel: The channel, one of the channels of the interface.

        Returns:
            The bit rate in Hz.

        Raises:
            ValueError: The interface does not use the channel.
        """
        self._check_channel(channel)
        return self._speeds[channel]

    def set_i2c_speed(self, speed: int, channel: int | None = None) -> None:
        """Set the I2C bit rate of a channel, or of all channels.

        E.g. 400000 for the FAST-MODE and 100000 for the STANDARD-MODE of
        VITA 46.11. The bit rate is kept when a channel is disabled or
        enabled and when the interface is opened again.

        Args:
            speed: The bit rate in Hz.
            channel: The channel, one of the channels of the interface, or
                None for all channels of the interface.

        Raises:
            ValueError: The interface does not use the channel.
            KcmError: The KCM failed to configure the channel.
        """
        channels = self.channels if channel is None else (channel,)
        for c in channels:
            self._check_channel(c)
        for c in channels:
            self._speeds[c] = speed
            device = self._device
            if device is not None:
                self._configure(device, c)

    @property
    def enabled_channels(self) -> tuple[int, ...]:
        """The channels of the interface that are not disabled."""
        return tuple(c for c in self.channels if c not in self._disabled)

    def disable_channel(self, channel: int) -> None:
        """Disable a channel, e.g. to simulate a failed IPMB.

        Nothing is sent on the channel any more. Its own address is set to
        `DISABLED_SLAVE_ADDRESS`, so the KCM acknowledges no message on
        it and the sender, e.g. an IPMC that sends its response, sees a
        failed transmission. A message the KCM still receives on it is
        recorded (see `received_channels()`) but not passed to the router.

        Args:
            channel: The channel, 0 for IPMB-A or 1 for IPMB-B, one of the
                channels of the interface.

        Raises:
            ValueError: The interface does not use the channel.
            KcmError: The KCM failed to configure the channel.
        """
        self._check_channel(channel)
        self._disabled.add(channel)
        device = self._device
        if device is not None:
            self._configure(device, channel)

    def enable_channel(self, channel: int) -> None:
        """Enable a channel disabled by `disable_channel()` again.

        Its own address is set to ``slave_address`` again.

        Args:
            channel: The channel, 0 for IPMB-A or 1 for IPMB-B, one of the
                channels of the interface.

        Raises:
            ValueError: The interface does not use the channel.
            KcmError: The KCM failed to configure the channel.
        """
        self._check_channel(channel)
        self._disabled.discard(channel)
        device = self._device
        if device is not None:
            self._configure(device, channel)

    def received_channels(self) -> list[int]:
        """Return the channels of the received messages, oldest first.

        All messages are recorded, responses and requests, also those on a
        disabled channel, at most `MAX_RECEIVED_CHANNELS`.

        Returns:
            The channel of each message received since the interface was
            opened or `clear_received_channels()` was called.
        """
        with self._received_lock:
            return [channel for channel, _ in self._received]

    def received_messages(self) -> list[tuple[int, bytes]]:
        """Return the received messages with their channels, oldest first.

        The same messages as `received_channels()`.

        Returns:
            The channel and the IPMB message, starting with the address
            it was sent to (rqSA of a response, rsSA of a request), of each
            message received since the interface was opened or
            `clear_received_channels()` was called.
        """
        with self._received_lock:
            return list(self._received)

    def clear_received_channels(self) -> None:
        """Forget the channels of the messages received so far."""
        with self._received_lock:
            self._received.clear()

    def _receive_channel_frame(self, channel: int, frame: bytes) -> None:
        with self._received_lock:
            self._received.append((channel, bytes(frame)))
        if channel in self._disabled:
            self._logger.debug('IPMB RX channel %d (disabled) [%s]', channel,
                               bytes(frame).hex(' '))
            return
        self._logger.debug('IPMB RX channel %d [%s]', channel,
                           bytes(frame).hex(' '))
        self._router.handle_frame(self, bytes(frame))

    @staticmethod
    def _check_status(reply: bytes) -> None:
        if len(reply) < 2:
            raise KcmError('invalid status reply')
        if reply[0] != 1:
            raise KcmError(f'KCM error code {reply[1]:d}')

    def _send_order(self) -> tuple[int, ...]:
        """Return the channels in the order to try for the next message.

        The first channel alternates from message to message, disabled
        channels are left out.
        """
        with self._next_channel_lock:
            first = self._next_channel
            self._next_channel = (first + 1) % len(self.channels)
        order = self.channels[first:] + self.channels[:first]
        return tuple(c for c in order if c not in self._disabled)

    def send_frame(self, frame: bytes) -> None:
        """Send a complete IPMB message, starting with rsSA.

        The rsSA is sent as the address of the I2C write, the KCM
        converts it to the 7-bit address. With both channels, the message
        is sent on the next channel, and on the other channel if that
        fails.

        Args:
            frame: The message.

        Raises:
            KcmError: The interface is not open, all its channels are
                disabled, or the KCM failed to send the message on all
                enabled channels, e.g. it was not acknowledged.
        """
        # the router thread sends responses, the interface may be closed
        # meanwhile
        device = self._device
        if device is None:
            raise KcmError('interface is not open')

        frame = bytes(frame)
        error: KcmError | None = None
        order = self._send_order()
        if not order:
            raise KcmError('all channels of the interface are disabled')
        for channel in order:
            logger.debug('IPMB TX channel %d [%s]', channel, frame.hex(' '))
            try:
                self._check_status(device.command(
                    CMD_SEND_MESSAGE, bytes((channel,)) + frame, RSP_STATUS))
                return
            except KcmError as e:
                logger.debug('IPMB TX channel %d failed: %s', channel, e)
                error = e
        assert error is not None
        raise error
