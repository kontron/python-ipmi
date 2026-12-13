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

"""Interface for the Linux IPMI driver of a remote host, over SSH.

:class:`IpmiDevSsh` logs in to a host over SSH (with paramiko) and starts
a small relay there with the host's ``python3``. The relay sends the
requests through the host's ipmi_devintf driver, e.g. ``/dev/ipmi0``, with
the same ioctls as :class:`~pyipmi.interfaces.ipmidev.IpmiDev`, so the
system interface (e.g. KCS) of a controller is tested from another machine
than the one it belongs to. Nothing has to be installed on the host but
Python 3.

The relay reads one request per line from its standard input and writes
the response as one line: ``<msgid> <addr_type> <channel> <slave_addr>
<lun> <netfn> <cmd> <timeout> [<data in hex>]`` in, ``<msgid> OK
[<response in hex>]``, ``<msgid> TIMEOUT``, ``<msgid> OSERROR <errno>
<text>`` or ``<msgid> ERROR <text>`` out, and ``<msgid> DROP <recv_type>
<netfn> <cmd> [<data in hex>]`` for each message of the driver that is not
the response. It ends when the SSH session is closed.

Example:
    Get the device ID of the BMC of the host 10.0.0.1::

        interface = pyipmi.interfaces.create_interface(
            'ipmidevssh', host='10.0.0.1', user='root', password='secret')
        ipmi = pyipmi.create_connection(interface)
        ipmi.target = pyipmi.Target(ipmb_address=0x20)
        with ipmi:
            print(ipmi.get_device_id())
"""

from __future__ import annotations

import base64
import ctypes
import inspect
import logging
import shlex
import threading
import time
from typing import Any

from ..errors import IpmiTimeoutError
from . import ipmidev
from .ipmidev import IpmiDev, IpmiIpmbAddr

logger = logging.getLogger(__name__)


# The relay runs on the host. The ctypes structures and the ioctl numbers
# are those of ipmidev, copied into the relay by _relay_source().
_RELAY_HEAD = '''\
import ctypes, fcntl, os, platform, select, sys, time
IPMI_MAX_MSG_LENGTH = {max_len}
IPMI_SYSTEM_INTERFACE_ADDR_TYPE = {si_type}
IPMI_RESPONSE_RECV_TYPE = {rsp_type}
'''

_RELAY_MAIN = '''
IPMICTL_RECEIVE_MSG_TRUNC = _ioc('rw', 11, ctypes.sizeof(IpmiRecv))
IPMICTL_SEND_COMMAND = _ioc('r', 13, ctypes.sizeof(IpmiReq))


def out(line):
    sys.stdout.write(line + '\\n')
    sys.stdout.flush()


def request(dev, fields):
    msgid, addr_type, channel, slave_addr, lun, netfn, cmd = (
        int(f) for f in fields[:7])
    timeout = float(fields[7])
    data = bytes.fromhex(fields[8]) if len(fields) > 8 else b''

    if addr_type == IPMI_SYSTEM_INTERFACE_ADDR_TYPE:
        addr = IpmiSystemInterfaceAddr(addr_type=addr_type, channel=channel,
                                       lun=lun)
    else:
        addr = IpmiIpmbAddr(addr_type=addr_type, channel=channel,
                            slave_addr=slave_addr, lun=lun)
    data_buf = ctypes.create_string_buffer(data, len(data) or 1)
    req = IpmiReq()
    req.addr = ctypes.addressof(addr)
    req.addr_len = ctypes.sizeof(addr)
    req.msgid = msgid
    req.msg.netfn = netfn
    req.msg.cmd = cmd
    req.msg.data_len = len(data)
    req.msg.data = ctypes.addressof(data_buf)
    fcntl.ioctl(dev, IPMICTL_SEND_COMMAND, req)

    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 'TIMEOUT'
        r, _, _ = select.select([dev], [], [], remaining)
        if dev not in r:
            return 'TIMEOUT'
        addr_buf = ctypes.create_string_buffer(
            ctypes.sizeof(IpmiIpmbAddr) + 16)
        rx_buf = ctypes.create_string_buffer(IPMI_MAX_MSG_LENGTH)
        recv = IpmiRecv()
        recv.addr = ctypes.addressof(addr_buf)
        recv.addr_len = ctypes.sizeof(addr_buf)
        recv.msg.data = ctypes.addressof(rx_buf)
        recv.msg.data_len = IPMI_MAX_MSG_LENGTH
        fcntl.ioctl(dev, IPMICTL_RECEIVE_MSG_TRUNC, recv)
        rx_data = rx_buf.raw[:recv.msg.data_len]
        if (recv.recv_type == IPMI_RESPONSE_RECV_TYPE
                and recv.msgid == msgid
                and recv.msg.netfn == netfn + 1
                and recv.msg.cmd == cmd):
            return 'OK ' + rx_data.hex()
        out('%d DROP %d %d %d %s' % (msgid, recv.recv_type, recv.msg.netfn,
                                     recv.msg.cmd, rx_data.hex()))


def serve(dev, lines):
    for line in lines:
        fields = line.split()
        if not fields:
            continue
        try:
            result = request(dev, fields)
        except OSError as e:
            result = 'OSERROR %d %s' % (e.errno or 0, e.strerror)
        except Exception as e:
            result = 'ERROR %s' % str(e).replace('\\n', ' ')
        out(fields[0] + ' ' + result)


if __name__ == '__main__':
    try:
        dev = os.open(sys.argv[1], os.O_RDWR)
    except OSError as e:
        out('- OSERROR %d %s' % (e.errno or 0, e.strerror))
        sys.exit(1)
    out('- READY')
    serve(dev, sys.stdin)
'''


def _relay_source() -> str:
    """Return the Python source of the relay that runs on the host."""
    parts = [_RELAY_HEAD.format(
        max_len=ipmidev.IPMI_MAX_MSG_LENGTH,
        si_type=ipmidev.IPMI_SYSTEM_INTERFACE_ADDR_TYPE,
        rsp_type=ipmidev.IPMI_RESPONSE_RECV_TYPE)]
    for obj in (ipmidev.IpmiMsg, ipmidev.IpmiReq, ipmidev.IpmiRecv,
                ipmidev.IpmiSystemInterfaceAddr, ipmidev.IpmiIpmbAddr,
                ipmidev._ioc):
        parts.append(inspect.getsource(obj))
    parts.append(_RELAY_MAIN)
    return '\n\n'.join(parts)


class IpmiDevSsh(IpmiDev):
    """This interface uses the Linux IPMI driver of a host over SSH.

    The requests are sent like those of :class:`IpmiDev`, but through the
    driver of the host ``host``, by a relay that :meth:`open` starts there
    over SSH, see :mod:`pyipmi.interfaces.ipmidevssh`. The targets are
    addressed as with :class:`IpmiDev`. The host needs ``python3``; this
    side needs paramiko.

    The host key of the host is not checked: a reinstalled host has a new
    one. If the host is reset, the SSH session ends and the requests fail
    until the interface is opened again.
    """

    NAME = 'ipmidevssh'

    # how long the SSH session may be quiet beyond the timeout of a request,
    # e.g. while the relay is started
    TRANSPORT_MARGIN = 10.0

    def __init__(self, host: str, user: str = 'root',
                 password: str | None = None, key_file: str | None = None,
                 port: str = '/dev/ipmi0', timeout: float = 10.0,
                 ssh_port: int = 22, connect_timeout: float = 10.0,
                 python: str = 'python3') -> None:
        """Create the interface.

        Args:
            host: The host name or IP address of the host.
            user: The user to log in as; it needs access to ``port``.
            password: The password, or the passphrase of ``key_file``.
                Without a password and key file, the keys of the SSH agent
                and ``~/.ssh`` are tried.
            key_file: A private key file to log in with.
            port: The character device of the driver on the host.
            timeout: The time to wait for a response in seconds.
            ssh_port: The SSH port of the host.
            connect_timeout: The time the SSH connection may take in
                seconds.
            python: The Python 3 interpreter of the host.

        Raises:
            RuntimeError: The paramiko module is not available.
        """
        try:
            import paramiko  # pylint: disable=import-outside-toplevel
        except ImportError:
            raise RuntimeError('No paramiko module found. You can not '
                               'use this interface.') from None
        self._paramiko = paramiko
        self.host = host
        self.user = user
        self.password = password or None
        self.key_file = key_file or None
        self.port = port
        self.timeout = timeout
        self.ssh_port = int(ssh_port)
        self.connect_timeout = connect_timeout
        self.python = python
        self._client: Any = None
        # the channel of the relay; the base class checks it as the device
        self._dev: Any = None
        self._rx_buf = b''
        self._msgid = 0
        self._lock = threading.Lock()

    def __str__(self) -> str:
        """Return the name, the login and the device of the interface."""
        return f'{self.NAME} {self.user}@{self.host}:{self.port}'

    def _relay_command(self) -> str:
        code = base64.b64encode(_relay_source().encode()).decode()
        script = f'import base64; exec(base64.b64decode("{code}"))'
        return (f'{shlex.quote(self.python)} -u -c {shlex.quote(script)} '
                f'{shlex.quote(self.port)}')

    def _connect(self) -> Any:
        """Log in to the host and return the paramiko SSH client."""
        client = self._paramiko.SSHClient()
        client.set_missing_host_key_policy(self._paramiko.AutoAddPolicy())
        try_keys = self.password is None and self.key_file is None
        client.connect(self.host, port=self.ssh_port, username=self.user,
                       password=None if self.key_file else self.password,
                       passphrase=self.password if self.key_file else None,
                       key_filename=self.key_file,
                       timeout=self.connect_timeout,
                       banner_timeout=self.connect_timeout,
                       auth_timeout=self.connect_timeout,
                       allow_agent=try_keys, look_for_keys=try_keys)
        transport = client.get_transport()
        if transport is not None:
            transport.set_keepalive(10)
        return client

    def open(self) -> None:
        """Log in to the host and start the relay.

        Raises:
            OSError: The relay cannot open the device, e.g. because the
                IPMI driver is not loaded.
            RuntimeError: The relay does not start.
        """
        self.close()
        self._client = self._connect()
        try:
            channel = self._client.get_transport().open_session()
            channel.exec_command(self._relay_command())
            self._dev = channel
            self._rx_buf = b''
            fields = self._read_line(self.connect_timeout
                                     + self.TRANSPORT_MARGIN).split(' ', 3)
            if fields[1:2] == ['OSERROR']:
                raise OSError(int(fields[2]), f'{self.port} on {self.host}: '
                              f'{fields[3] if len(fields) > 3 else ""}')
            if fields[1:2] != ['READY']:
                raise RuntimeError(f'the relay on {self.host} did not start: '
                                   f'{" ".join(fields)}')
        except BaseException:
            self.close()
            raise
        logger.debug('ipmidevssh relay on %s:%s ready', self.host, self.port)

    def close(self) -> None:
        """End the relay and the SSH session, if open."""
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:  # pylint: disable=broad-except
                pass
            self._dev = None
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # pylint: disable=broad-except
                pass
            self._client = None

    def _stderr(self) -> str:
        channel = self._dev
        text = b''
        try:
            while channel.recv_stderr_ready():
                text += channel.recv_stderr(4096)
        except Exception:  # pylint: disable=broad-except
            pass
        return text.decode(errors='replace').strip()

    def _read_line(self, timeout: float) -> str:
        channel = self._get_dev()
        deadline = time.monotonic() + timeout
        while b'\n' not in self._rx_buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IpmiTimeoutError()
            channel.settimeout(remaining)
            try:
                data = channel.recv(4096)
            except TimeoutError:
                raise IpmiTimeoutError() from None
            if not data:
                stderr = self._stderr()
                raise ConnectionError(
                    f'the SSH session to {self.host} has ended'
                    + (f': {stderr}' if stderr else ''))
            self._rx_buf += data
        line, self._rx_buf = self._rx_buf.split(b'\n', 1)
        return line.decode()

    def _send(self, addr: ctypes.Structure, netfn: int, cmdid: int,
              data: bytes, msgid: int) -> None:
        slave_addr = addr.slave_addr if isinstance(addr, IpmiIpmbAddr) else 0
        line = (f'{msgid} {addr.addr_type} {addr.channel} {slave_addr} '
                f'{addr.lun} {netfn} {cmdid} {self.timeout} {data.hex()}\n')
        self._get_dev().sendall(line.encode())

    def _receive(self, msgid: int, netfn: int, cmdid: int) -> bytes:
        deadline = time.monotonic() + self.timeout + self.TRANSPORT_MARGIN
        while True:
            fields = self._read_line(deadline - time.monotonic()).split(' ')
            if fields[0] != str(msgid):
                logger.debug('ipmidevssh line of another request dropped: %s',
                             ' '.join(fields))
                continue
            kind = fields[1] if len(fields) > 1 else ''
            if kind == 'OK':
                return bytes.fromhex(fields[2] if len(fields) > 2 else '')
            if kind == 'DROP':
                logger.debug('ipmidev RX dropped type %s netfn %02Xh cmd '
                             '%02Xh [%s]', fields[2], int(fields[3]),
                             int(fields[4]),
                             bytes.fromhex(fields[5]).hex(' ')
                             if len(fields) > 5 else '')
                continue
            if kind == 'TIMEOUT':
                raise IpmiTimeoutError()
            if kind == 'OSERROR':
                raise OSError(int(fields[2]), ' '.join(fields[3:]))
            raise RuntimeError(f'ipmidevssh relay on {self.host}: '
                               f'{" ".join(fields[1:])}')
