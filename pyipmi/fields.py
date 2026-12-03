#!/usr/bin/env python


from __future__ import annotations

import array
from collections.abc import Sequence

from .errors import DecodingError
from .utils import py3_array_tobytes


def auxiliary_to_string(auxiliary: Sequence[int]) -> str:
    """Return an auxiliary revision in hex, e.g. ``'[01 03 00 00]'``.

    Used for the auxiliary bytes of the HPM.1 version fields and the
    auxiliary firmware revision of Get Device ID.
    """
    return f"[{bytes(auxiliary).hex(' ')}]"


class VersionField:
    """This class represent the Version fields defines by IPMI.

    Introduced with HPM the version field can hold additional auxiliary bytes.
    """

    VERSION_FIELD_LEN = 2
    VERSION_WITH_AUX_FIELD_LEN = 6

    def __init__(self, data: str | Sequence[int] | None = None) -> None:
        self.major: int | None = None
        self.minor: int | None = None
        #: The auxiliary revision (4 bytes), None if the field has none.
        self.auxiliary: array.array | None = None
        if data:
            self._from_data(data)

    def _from_data(self, data: str | Sequence[int]) -> None:
        if isinstance(data, str):
            data = [ord(c) for c in data]

        buf = array.array('B', data)
        self._decode_data(buf[0:2])
        if len(buf) == self.VERSION_WITH_AUX_FIELD_LEN:
            self.auxiliary = buf[2:6]

    @classmethod
    def create(cls, major: int, minor: int,
               auxiliary: Sequence[int] | None = None) -> VersionField:
        """Create a version field, e.g. ``create(4, 50)`` for 4.50.

        Args:
            major: The major version (0 to 127).
            minor: The minor version (0 to 99), encoded as two BCD digits,
                or 0xff.
            auxiliary: The auxiliary revision (4 bytes), only in the HPM.1
                version fields with auxiliary bytes.

        Raises:
            ValueError: A value is out of range.
        """
        if not 0 <= major <= 127:
            raise ValueError(f'invalid major version {major}, not 0 to 127')
        if not 0 <= minor <= 99 and minor != 0xff:
            raise ValueError(f'invalid minor version {minor}, not 0 to 99')
        field = cls()
        field.major = major
        field.minor = minor
        if auxiliary is not None:
            if len(auxiliary) != 4:
                raise ValueError('the auxiliary revision has 4 bytes, not '
                                 f'{len(auxiliary)}')
            field.auxiliary = array.array('B', auxiliary)
        return field

    def to_data(self) -> bytes:
        """Encode the version field.

        Returns:
            The major version and the minor version as BCD digits, followed by
            the auxiliary revision if the field has one.

        Raises:
            ValueError: The field has no version.
        """
        if self.major is None or self.minor is None:
            raise ValueError('the version field has no version')
        minor = self.minor
        if minor != 0xff:
            minor = (minor // 10) << 4 | minor % 10
        data = bytes((self.major, minor))
        if self.auxiliary is not None:
            data += bytes(self.auxiliary)
        return data

    def __str__(self) -> str:
        return self.version_to_string()

    def _decode_data(self, data: array.array) -> None:
        """`data` is array.array."""
        self.major = data[0]

        if data[1] == 0xff:
            self.minor = data[1]
        elif data[1] >> 4 <= 9 and data[1] & 0xf <= 9:
            # two BCD digits, 0xa - 0xf are no digits
            self.minor = int(py3_array_tobytes(data[1:2]).decode('bcd+'))
        else:
            raise DecodingError(f'invalid BCD minor version 0x{data[1]:02x}')

    def _minor_to_string(self) -> str:
        """Return the two BCD digits of the minor version, like ipmitool."""
        if self.minor == 0xff:
            return 'ff'
        return f'{self.minor:02d}'

    def version_to_string(self, auxiliary: bool = False) -> str:
        """Return the version as string, e.g. ``'4.50'`` or ``'4.05'``.

        The minor version has two digits, so that 4.05 is not printed as
        4.5, which reads as 4.50. The minor version 0xff is printed as
        ``ff``.

        Args:
            auxiliary: Append the auxiliary revision if the field has one,
                e.g. ``'4.50 (aux [01 03 00 00])'``.
        """
        version = f"{self.major}.{self._minor_to_string()}"
        if auxiliary and self.auxiliary is not None:
            version += f' (aux {auxiliary_to_string(self.auxiliary)})'
        return version


class IpmiVersionField(VersionField):
    """The IPMI version of Get Device ID, e.g. 2.0.

    The major and the minor version are one BCD digit each, so the minor
    version is printed with one digit.
    """

    def _minor_to_string(self) -> str:
        return f'{self.minor}'


def _unpack6bitascii(data: Sequence[int]) -> str:
    """Unpack the 6bit ascii encoded string.

    The characters are packed in groups of 3 bytes, the last group can be
    shorter, e.g. 5 characters take 4 bytes.
    """
    count = len(data) * 8 // 6
    data = list(data) + [0] * (-len(data) % 3)
    string = ''
    for i in range(0, len(data), 3):
        d = data[i:i+3]
        string += chr(0x20 + (d[0] & 0x3f))
        string += chr(0x20 + (((d[0] & 0xc0) >> 6) | ((d[1] & 0xf) << 2)))
        string += chr(0x20 + (((d[1] & 0xf0) >> 4) | ((d[2] & 0x3) << 4)))
        string += chr(0x20 + ((d[2] & 0xfc) >> 2))
    return string[:count]


class TypeLengthString:
    """A field in the TYPE/LENGTH BYTE FORMAT.

    The format is specified by the Platform Management FRU Information
    Storage Definition v1.0.

    In addition the difference to the 'FRU Information Storage Definition' to
    the variant used in Type/Length for the Device ID String used in the SDR.
    """

    TYPE_FRU_BINARY = 0
    TYPE_SDR_UNICODE = 0
    TYPE_BCD_PLUS = 1
    TYPE_6BIT_ASCII = 2
    TYPE_ASCII_OR_UTF16 = 3

    # the language codes of English, the other languages use UTF-16
    LANGUAGE_CODES_ENGLISH = (0, 25)

    def __init__(self, data: Sequence[int] | None = None, offset: int = 0,
                 force_lang_eng: bool = False, sdr: bool = False,
                 language_code: int = 0) -> None:
        self._sdr = sdr
        self._language_code = language_code
        if data:
            self._from_data(data, offset, force_lang_eng)

    def __str__(self) -> str:
        if self.field_type is self.TYPE_FRU_BINARY:
            return ' '.join(f'{b:02x}' for b in self.raw)
        else:
            return self.string.replace('\x00', '')

    def _from_data(self, data: Sequence[int], offset: int = 0,
                   force_lang_eng: bool = False) -> None:
        self.offset = offset
        self.field_type = data[offset] >> 6 & 0x3
        self.length = data[offset] & 0x3f

        self.raw = data[offset+1:offset+1+self.length]

        if self.field_type == self.TYPE_BCD_PLUS:
            self.string = bytes(self.raw).decode('bcd+')
        elif self.field_type == self.TYPE_6BIT_ASCII:
            self.string = _unpack6bitascii(self.raw)
        elif (self.field_type == self.TYPE_ASCII_OR_UTF16 and not self._sdr
              and not force_lang_eng
              and self._language_code not in self.LANGUAGE_CODES_ENGLISH):
            # 2-byte Unicode, LS byte first, if the language is not English
            self.string = bytes(self.raw).decode('utf-16-le', 'replace')
        else:
            chr_data = ''.join([chr(c) for c in self.raw])
            self.string = chr_data


class FruTypeLengthString(TypeLengthString):
    """A field of the FRU data in the TYPE/LENGTH BYTE FORMAT.

    A field of type 11b is 8-bit ASCII + Latin 1 if the language code of
    its area is English or `force_lang_eng` is set, e.g. for a serial
    number, and 2-byte Unicode otherwise.
    """

    def __init__(self, data: Sequence[int] | None = None, offset: int = 0,
                 force_lang_eng: bool = False,
                 language_code: int = 0) -> None:
        super().__init__(data, offset, force_lang_eng, sdr=False,
                         language_code=language_code)


class SdrTypeLengthString(TypeLengthString):

    def __init__(self, data: Sequence[int] | None = None, offset: int = 0,
                 force_lang_eng: bool = False) -> None:
        super().__init__(data, sdr=True)
