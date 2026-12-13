#!/usr/bin/env python

import ctypes
import errno
import os

import pytest
from unittest.mock import patch

import pyipmi
from pyipmi.errors import IpmiTimeoutError
from pyipmi.interfaces import create_interface
from pyipmi.interfaces import ipmidev, ipmidevssh
from pyipmi.interfaces.ipmidev import IpmiIpmbAddr, IpmiSystemInterfaceAddr
from pyipmi.interfaces.ipmidevssh import IpmiDevSsh

from .test_ipmidev import DEVICE_ID_RSP, FakeDriver, device_id_responder

pytest.importorskip('paramiko')


def load_relay():
    """Return the namespace of the relay, without running its main part."""
    namespace = {'__name__': 'relay'}
    exec(compile(ipmidevssh._relay_source(), 'relay', 'exec'), namespace)
    # the relay has copies of the structures of ipmidev; FakeDriver checks
    # for the originals
    for name in ('IpmiReq', 'IpmiRecv', 'IpmiSystemInterfaceAddr',
                 'IpmiIpmbAddr'):
        assert ctypes.sizeof(namespace[name]) == \
            ctypes.sizeof(getattr(ipmidev, name))
        namespace[name] = getattr(ipmidev, name)
    return namespace


class FakeChannel:
    """A paramiko channel to the relay, which runs in this process."""

    def __init__(self, relay, dev, start='- READY'):
        self.relay = relay
        self.dev = dev
        self.start = start
        self.rx = b''
        self.lines = []
        self.closed = False
        relay['out'] = self._out

    def _out(self, line):
        self.rx += line.encode() + b'\n'

    def exec_command(self, command):
        self.command = command
        if self.start is not None:
            self._out(self.start)

    def sendall(self, data):
        line = data.decode()
        self.lines.append(line)
        self.relay['serve'](self.dev, [line])

    def settimeout(self, timeout):
        pass

    def recv(self, size):
        if self.closed:
            return b''
        if not self.rx:
            raise TimeoutError()
        data, self.rx = self.rx[:size], self.rx[size:]
        return data

    def recv_stderr_ready(self):
        return False

    def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, channel):
        self.channel = channel
        self.closed = False

    def get_transport(self):
        return self

    def open_session(self):
        return self.channel

    def close(self):
        self.closed = True


@pytest.fixture
def relay_factory():
    r, w = os.pipe()
    os.close(w)
    active = []

    def create(responder=device_id_responder, start='- READY'):
        driver = FakeDriver(responder)
        for p in (patch('fcntl.ioctl', new=driver.ioctl),
                  patch('select.select', new=driver.select)):
            p.start()
            active.append(p)
        channel = FakeChannel(load_relay(), r, start)
        client = FakeClient(channel)
        p = patch.object(IpmiDevSsh, '_connect', return_value=client)
        p.start()
        active.append(p)
        return driver, channel, client

    yield create
    for p in active:
        p.stop()
    os.close(r)


def open_intf(**kwargs):
    intf = IpmiDevSsh('10.0.0.1', password='secret', **kwargs)
    intf.open()
    return intf


def test_create_interface():
    intf = create_interface('ipmidevssh', host='10.0.0.1', user='admin',
                            password='secret', port='/dev/ipmi1')
    assert isinstance(intf, IpmiDevSsh)
    assert (intf.host, intf.user, intf.port) == ('10.0.0.1', 'admin',
                                                 '/dev/ipmi1')


def test_relay_source_compiles():
    load_relay()


def test_relay_command_runs_the_relay_on_the_device():
    intf = IpmiDevSsh('10.0.0.1', port='/dev/ipmi1', python='/usr/bin/python3')
    command = intf._relay_command()
    assert command.startswith('/usr/bin/python3 -u -c ')
    assert command.endswith(' /dev/ipmi1')


def test_system_interface(relay_factory):
    driver, channel, _ = relay_factory()
    intf = open_intf()
    try:
        rsp = intf.send_and_receive_raw(pyipmi.Target(0x20), 0, 6, b'\x01')
    finally:
        intf.close()

    assert rsp == DEVICE_ID_RSP
    addr, netfn, cmd, data = driver.requests[0]
    assert isinstance(addr, IpmiSystemInterfaceAddr)
    assert addr.channel == ipmidev.IPMI_BMC_CHANNEL
    assert addr.lun == 0
    assert (netfn, cmd, data) == (6, 1, b'')


def test_request_data_and_lun(relay_factory):
    driver, _, _ = relay_factory()
    intf = open_intf()
    try:
        intf.send_and_receive_raw(pyipmi.Target(), 2, 0x2e, b'\x01\x02\x03')
    finally:
        intf.close()

    addr, netfn, cmd, data = driver.requests[0]
    assert isinstance(addr, IpmiSystemInterfaceAddr)
    assert addr.lun == 2
    assert (netfn, cmd, data) == (0x2e, 1, b'\x02\x03')


def test_routing_one_bridge(relay_factory):
    driver, _, _ = relay_factory()
    intf = open_intf()
    target = pyipmi.Target(0x72, routing=[(0x20, 0x20, 7), (0x20, 0x72, None)])
    try:
        intf.send_and_receive_raw(target, 0, 6, b'\x01')
    finally:
        intf.close()

    addr = driver.requests[0][0]
    assert isinstance(addr, IpmiIpmbAddr)
    assert addr.addr_type == ipmidev.IPMI_IPMB_ADDR_TYPE
    assert (addr.channel, addr.slave_addr) == (7, 0x72)


def test_drops_unrelated_messages(relay_factory):
    def responder(addr, netfn, cmd, data):
        return [
            (ipmidev.IPMI_RESPONSE_RECV_TYPE, -1, netfn + 1, cmd, b'\xff'),
            (2, 0, 0, 0, b'\x01\x02'),  # async event
            (ipmidev.IPMI_RESPONSE_RECV_TYPE, 0, netfn + 1, cmd,
             DEVICE_ID_RSP),
        ]

    relay_factory(responder)
    intf = open_intf()
    try:
        rsp = intf.send_and_receive_raw(pyipmi.Target(0x20), 0, 6, b'\x01')
    finally:
        intf.close()

    assert rsp == DEVICE_ID_RSP


def test_timeout(relay_factory):
    _, channel, _ = relay_factory(lambda addr, netfn, cmd, data: [])
    intf = open_intf(timeout=0.1)
    try:
        with pytest.raises(IpmiTimeoutError):
            intf.send_and_receive_raw(pyipmi.Target(0x20), 0, 6, b'\x01')
    finally:
        intf.close()

    assert channel.lines[0].split()[7] == '0.1'


def test_driver_error_is_an_os_error(relay_factory):
    def ioctl(fd, request, arg):
        raise OSError(errno.EBUSY, 'Device or resource busy')

    relay_factory()
    intf = open_intf()
    try:
        with patch('fcntl.ioctl', new=ioctl):
            with pytest.raises(OSError) as e:
                intf.send_and_receive_raw(pyipmi.Target(0x20), 0, 6, b'\x02')
    finally:
        intf.close()

    assert e.value.errno == errno.EBUSY


def test_device_cannot_be_opened(relay_factory):
    _, _, client = relay_factory(start='- OSERROR 2 No such file or directory')
    with pytest.raises(OSError) as e:
        open_intf()

    assert e.value.errno == errno.ENOENT
    assert client.closed


def test_session_ended(relay_factory):
    _, channel, _ = relay_factory()
    intf = open_intf()
    channel.closed = True
    try:
        with pytest.raises(ConnectionError):
            intf.send_and_receive_raw(pyipmi.Target(0x20), 0, 6, b'\x01')
    finally:
        intf.close()


def test_get_device_id(relay_factory):
    relay_factory()
    intf = open_intf()
    ipmi = pyipmi.create_connection(intf)
    ipmi.target = pyipmi.Target(0x20)
    try:
        device_id = ipmi.get_device_id()
    finally:
        intf.close()

    assert device_id.device_id == 0x0c


def test_not_open():
    intf = IpmiDevSsh('10.0.0.1')
    with pytest.raises(RuntimeError):
        intf.send_and_receive_raw(pyipmi.Target(0x20), 0, 6, b'\x01')
