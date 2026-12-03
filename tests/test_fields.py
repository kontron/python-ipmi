#!/usr/bin/env python

import pytest

from array import array

from pyipmi.fields import (VersionField, IpmiVersionField,
                           FruTypeLengthString, SdrTypeLengthString,
                           auxiliary_to_string)
from pyipmi.errors import DecodingError


def test_versionfield_object():
    version = VersionField([1, 0x99])
    assert version.major == 1
    assert version.minor == 99

    version = VersionField('\x00\x99')
    assert version.major == 0
    assert version.minor == 99


def test_versionfield_invalid():
    version = VersionField('\x00\xff')
    assert version.major == 0
    assert version.minor == 255


def test_versionfield_decoding_error():
    with pytest.raises(DecodingError):
        version = VersionField('\x00\x9a')  # noqa:F841


@pytest.mark.parametrize('minor', [0x1a, 0x0f, 0x5c, 0xa0, 0x9a])
def test_versionfield_invalid_bcd(minor):
    # 0xa - 0xf are no BCD digits, e.g. 0x1a must not be decoded as 1
    with pytest.raises(DecodingError):
        VersionField(bytes([1, minor]))


def test_versionfield_auxiliary():
    version = VersionField(b'\x04\x50\x01\x03\x00\x00')
    assert list(version.auxiliary) == [1, 3, 0, 0]
    assert version.version_to_string() == '4.50'
    assert str(version) == '4.50'
    assert version.version_to_string(auxiliary=True) == \
        '4.50 (aux [01 03 00 00])'
    assert version.to_data() == b'\x04\x50\x01\x03\x00\x00'


def test_versionfield_without_auxiliary():
    version = VersionField(b'\x04\x50')
    assert version.auxiliary is None
    assert version.version_to_string(auxiliary=True) == '4.50'
    assert version.to_data() == b'\x04\x50'


@pytest.mark.parametrize('data, string', [
    # 4.05 must not be printed as 4.5, which reads as 4.50
    (b'\x04\x05', '4.05'),
    (b'\x04\x50', '4.50'),
    (b'\x04\x00', '4.00'),
    (b'\x7f\xff', '127.ff'),
])
def test_versionfield_minor_two_digits(data, string):
    assert str(VersionField(data)) == string


def test_ipmiversionfield():
    # the IPMI version has one digit each, e.g. 2.0 and 1.5
    assert str(IpmiVersionField((2, 0))) == '2.0'
    assert str(IpmiVersionField((1, 5))) == '1.5'


def test_auxiliary_to_string():
    assert auxiliary_to_string([0x0b, 0x0a, 0x0d, 0x00]) == '[0b 0a 0d 00]'


def test_FruTypeLengthString_6bitascii():
    f = FruTypeLengthString(b'\x83d\xc9\xb2\xde', 0)
    assert f.string == 'DELL'


def pack6bitascii(string):
    """Pack a string in 6-bit ASCII, the first character in the low bits."""
    value = 0
    for (i, c) in enumerate(string):
        value |= (ord(c) - 0x20) << (6 * i)
    length = (len(string) * 6 + 7) // 8
    return value.to_bytes(length, 'little')


@pytest.mark.parametrize('string', [
    'A', 'AB', 'ABC', 'IPMI', 'IPMI5', 'KONTRO', 'KONTRON', 'KONTRON1',
    'KONTRON12',
])
def test_FruTypeLengthString_6bitascii_length(string):
    # the last group of 3 bytes can be shorter, e.g. 5 characters take 4
    # bytes. Unused characters of the last byte are decoded as spaces.
    packed = pack6bitascii(string)
    data = bytes([0x80 | len(packed)]) + packed
    f = FruTypeLengthString(data, 0)
    assert f.string == string.ljust(len(packed) * 8 // 6)


def test_SdrTypeLengthString_bcd_plus_from_array():
    # the SDR passes the device ID string as array
    f = SdrTypeLengthString(data=array('B', [0x42, 0x12, 0x34]))
    assert f.string == '1234'
