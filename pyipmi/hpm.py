# Copyright (c) 2014  Kontron Europe GmbH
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

"""PICMG HPM.1 firmware upgrade of IPM controllers.

The PICMG HPM.1 specification defines the upgrade of the firmware
components of an IPM controller. A controller has up to eight components,
for example a boot loader and the operational firmware. An upgrade image
(``.hpm`` file) contains the firmware of one or more components and the
actions to perform for them.

The commands are the methods of :class:`Hpm`, which are available on
:class:`pyipmi.Ipmi`. An upgrade image is read and written with
:class:`UpgradeImage`.

Example:
    Install component 1 of an upgrade image and show its version::

        ipmi.install_component_from_file('firmware.hpm', 1)
        print(ipmi.get_component_property(
            1, pyipmi.hpm.PROPERTY_CURRENT_VERSION))

    Write an upgrade image with the firmware of component 1::

        from pyipmi.fields import VersionField
        from pyipmi.hpm import (UpgradeActionRecordPrepare,
                                UpgradeActionRecordUploadForUpgrade,
                                UpgradeImage, UpgradeImageHeaderRecord)

        version = VersionField.create(1, 2)
        header = UpgradeImageHeaderRecord.create(
            device_id=4, manufacturer_id=15000, product_id=1701,
            components=[1], firmware_revision=version)
        image = UpgradeImage.create(header, [
            UpgradeActionRecordPrepare.create(0x02),
            UpgradeActionRecordUploadForUpgrade.create(
                0x02, version, 'IPM Controller', firmware)])
        image.write('firmware.hpm')
"""

from __future__ import annotations

import codecs
import struct
import collections
import hashlib
import time

from array import array
from collections.abc import Sequence

from .errors import (CompletionCodeError, HpmError, IpmiTimeoutError,
                     RetryError)
from .msgs import create_request_by_name, Message
from .msgs import constants
from .utils import check_rsp_completion_code, bcd_search
from .utils import py3dec_unic_bytes_fix, py3_array_tobytes
from .state import State
from .fields import VersionField
from .constants import manufacturer_name
from .mixin import IpmiMixin


PROPERTY_GENERAL_PROPERTIES = 0
PROPERTY_CURRENT_VERSION = 1
PROPERTY_DESCRIPTION_STRING = 2
PROPERTY_ROLLBACK_VERSION = 3
PROPERTY_DEFERRED_VERSION = 4
PROPERTY_OEM = list(range(192, 255))

# actions of the Initiate Upgrade Action command
ACTION_BACKUP_COMPONENT = 0x00
ACTION_PREPARE_COMPONENT = 0x01
ACTION_UPLOAD_FOR_UPGRADE = 0x02
ACTION_UPLOAD_FOR_COMPARE = 0x03

# action types of the upgrade image action records
IMAGE_ACTION_BACKUP_COMPONENTS = 0x00
IMAGE_ACTION_PREPARE_COMPONENTS = 0x01
IMAGE_ACTION_UPLOAD_FIRMWARE_IMAGE = 0x02

# the image capabilities of the upgrade image header, in the order of the
# global capabilities of Get Target Upgrade Capabilities
IMAGE_CAPABILITY_SELF_TEST = 0x01
IMAGE_CAPABILITY_AUTOMATIC_ROLLBACK = 0x02
IMAGE_CAPABILITY_MANUAL_ROLLBACK = 0x04
IMAGE_CAPABILITY_SERVICES_AFFECTED = 0x08

# the IPMC global capabilities of Get Target Upgrade Capabilities (HPM.1
# Table 3-3), bit 0 first: the field of the response and the name in
# TargetUpgradeCapabilities.capabilities
TARGET_CAPABILITIES = (
    ('selftest', 'self_test'),
    ('automatic_rollback', 'automatic_rollback'),
    ('manual_rollback', 'manual_rollback'),
    ('services_affected_by_upgrade', 'services_affected'),
    ('deferred_activation', 'deferred_activation'),
    ('ipmc_degraded_during_upgrade', 'ipmc_degraded_during_upgrade'),
    ('automatic_rollback_overriden', 'automatic_rollback_overridden'),
    ('firmware_upgrade_undesirable', 'firmware_upgrade_undesirable'),
)

# the unit of the timeouts of Get Target Upgrade Capabilities in seconds
TARGET_TIMEOUT_UNIT = 5

# the length of the description of an upload action record
IMAGE_DESCRIPTION_LENGTH = 21

CC_LONG_DURATION_CMD_IN_PROGRESS = 0x80

# an IPMB message is limited to 32 bytes, this leaves 25 bytes request data
IPMB_MAX_REQUEST_DATA_SIZE = 25
# a bridged message is embedded in a Send Message request on the IPMB
SEND_MESSAGE_OVERHEAD = 8
# PICMG identifier and block number of the Upload Firmware Block request
UPLOAD_FIRMWARE_BLOCK_HEADER_SIZE = 2

CC_GET_COMP_PROP_UPGRADE_NOT_SUPPORTED_OVER_INTF = 0x81
CC_GET_COMP_PROP_INVALID_COMPONENT = 0x82
CC_GET_COMP_PROP_INVALID_PROPERTIES_SELECTOR = 0x83

CC_INITIATE_UPGRADE_CMD_IN_PROGRESS = 0x80
CC_INITIATE_UPGRADE_INVALID_COMPONENT = 0x81

CC_QUERY_SELFTEST_COMPLETED = 0x00
CC_QUERY_SELFTEST_IN_PROGRESS = 0x80
CC_QUERY_SELFTEST_UPGRADE_NOT_SUPPORTED_OVER_INTF = 0x81
CC_QUERY_SELFTEST_NO_RESULTS_AVAILABLE = 0xD5

CC_ABORT_UPGRADE_CANNOT_ABORT = 0x80
CC_ABORT_UPGRADE_CANNOT_RESUME_OPERATION = 0x81


class Hpm(IpmiMixin):
    """HPM.1 firmware upgrade commands, available on :class:`pyipmi.Ipmi`.

    The ``install_*`` and ``compare_*`` methods perform the complete
    upgrade or compare of a component, the other methods send the single
    HPM.1 commands.

    A command that takes longer is answered with the completion code 0x80
    (``CC_LONG_DURATION_CMD_IN_PROGRESS``). The ``*_and_wait`` methods then
    poll the upgrade status until the command is completed.
    """

    @staticmethod
    def _get_component_count(components: int) -> int:
        """Return the number of components."""
        return bin(components).count('1')

    def get_target_upgrade_capabilities(self) -> TargetUpgradeCapabilities:
        """Get the upgrade capabilities of the controller.

        Returns:
            The HPM.1 version and the components of the controller.
        """
        rsp = self.send_message_by_name('GetTargetUpgradeCapabilities')
        return TargetUpgradeCapabilities(rsp)

    def get_component_property(self, component_id: int,
                               property_id: int) -> ComponentProperty | None:
        """Get a property of a component.

        Args:
            component_id: The component number (0-7).
            property_id: The property, one of the ``PROPERTY_*`` constants.

        Returns:
            The decoded property, None for an unknown property.

        Raises:
            CompletionCodeError: The controller rejected the request, e.g. for
                a property the component does not have.
            NotImplementedError: The property is an OEM property.
        """
        rsp = self.send_message_by_name('GetComponentProperties',
                                        id=component_id,
                                        selector=property_id)
        return ComponentProperty.from_data(property_id, rsp.data)

    def get_component_properties(self,
                                 component_id: int) -> list[ComponentProperty]:
        """Get the standard properties of a component.

        Properties that cannot be read are skipped.

        Args:
            component_id: The component number (0-7).

        Returns:
            The properties of the component.
        """
        properties = []
        for p in (PROPERTY_GENERAL_PROPERTIES, PROPERTY_CURRENT_VERSION,
                  PROPERTY_DESCRIPTION_STRING, PROPERTY_ROLLBACK_VERSION,
                  PROPERTY_DEFERRED_VERSION):
            try:
                prop = self.get_component_property(component_id, p)
                if prop is not None:
                    properties.append(prop)
            except CompletionCodeError as e:
                if e.cc == CC_GET_COMP_PROP_INVALID_PROPERTIES_SELECTOR:
                    continue
        return properties

    def find_component_id_by_descriptor(self, descriptor: str) -> int | None:
        """Find a component by its description string.

        Args:
            descriptor: The description string of the component.

        Returns:
            The component number, None if no component has the description.
        """
        caps = self.get_target_upgrade_capabilities()
        for component_id in caps.components:
            prop = self.get_component_property(component_id,
                                               PROPERTY_DESCRIPTION_STRING)
            if isinstance(prop, ComponentPropertyDescriptionString):
                if prop.description == descriptor:
                    return component_id
        return None

    def abort_firmware_upgrade(self) -> None:
        """Abort a firmware upgrade in progress.

        Raises:
            CompletionCodeError: The upgrade cannot be aborted.
        """
        self.send_message_by_name('AbortFirmwareUpgrade')

    def initiate_upgrade_action(self, components_mask: int, action: int) -> None:
        """Initiate an upgrade action.

        Args:
            components_mask: Bit mask of the components, bit n selects
                component n.
            action: One of ``ACTION_BACKUP_COMPONENT``,
                ``ACTION_PREPARE_COMPONENT``, ``ACTION_UPLOAD_FOR_UPGRADE``
                or ``ACTION_UPLOAD_FOR_COMPARE``.

        Raises:
            HpmError: An upload action selects more than one component.
        """
        if action in (ACTION_UPLOAD_FOR_UPGRADE, ACTION_UPLOAD_FOR_COMPARE):
            if self._get_component_count(components_mask) != 1:
                raise HpmError("more than 1 component not support for action")

        self.send_message_by_name('InitiateUpgradeAction',
                                  components=components_mask, action=action)

    def initiate_upgrade_action_and_wait(self, components_mask: int, action: int,
                                         timeout: float = 2,
                                         interval: float = 0.1) -> None:
        """Initiate an upgrade action and wait until it is completed.

        Args:
            components_mask: Bit mask of the components, bit n selects
                component n.
            action: The action, see :meth:`initiate_upgrade_action`.
            timeout: The maximum time in seconds to wait for the action.
            interval: The interval in seconds of the status polls.

        Raises:
            HpmError: The controller rejected the action or it did not
                complete within the timeout, or an upload action selects
                more than one component.
        """
        try:
            self.initiate_upgrade_action(components_mask, action)
        except CompletionCodeError as e:
            if e.cc == CC_LONG_DURATION_CMD_IN_PROGRESS:
                self.wait_for_long_duration_command(
                        constants.CMDID_HPM_INITIATE_UPGRADE_ACTION,
                        timeout, interval)
            else:
                raise HpmError('initiate_upgrade_action '
                               f'CC=0x{e.cc:02x}') from e

    def upload_firmware_block(self, block_number: int, data: bytes) -> None:
        """Upload a block of a firmware image.

        Args:
            block_number: The block number, it wraps around after 255.
            data: The firmware data of the block.

        Raises:
            CompletionCodeError: The controller rejected the block.
        """
        if isinstance(data, str):
            data = [ord(c) for c in data]

        self.send_message_by_name('UploadFirmwareBlock', number=block_number,
                                  data=data)

    def _determine_max_block_size(self) -> int:
        """Return the maximum firmware data length of an upload block.

        A message sent directly by the interface is limited by the
        interface, a bridged message by the IPMB message length. Each
        additional bridge embeds the message in another Send Message
        request on the IPMB.
        """
        routing = getattr(self.target, 'routing', None)
        bridges = len(routing) - 1 if routing else 0
        if bridges > 0:
            size = IPMB_MAX_REQUEST_DATA_SIZE \
                - (bridges - 1) * SEND_MESSAGE_OVERHEAD
        else:
            max_size = getattr(self.interface, 'MAX_REQUEST_DATA_SIZE', None)
            if isinstance(max_size, int):
                size = max_size
            else:
                size = IPMB_MAX_REQUEST_DATA_SIZE
        return size - UPLOAD_FIRMWARE_BLOCK_HEADER_SIZE

    def upload_binary(self, binary: bytes, timeout: float = 2,
                      interval: float = 0.1, retry: int = 3) -> None:
        """Upload all firmware blocks from a binary.

        The block size is determined from the interface and the routing to
        the target. If the target rejects the length of the first block,
        the block size is reduced until a block is accepted.

        Args:
            binary: The firmware image.
            timeout: The maximum time in seconds to wait for a block that is
                processed as long duration command.
            interval: The interval in seconds of the status polls.
            retry: The number of times a block is sent if it times out.

        Raises:
            HpmError: The controller rejected a block.
            IpmiTimeoutError: A block timed out ``retry`` times.
        """
        block_number = 0
        block_size = self._determine_max_block_size()
        block_size_accepted = False
        offset = 0

        while offset < len(binary):
            chunk = binary[offset:offset + block_size]
            block_size_reduced = False
            # a timed out block is sent again, up to `retry` times
            for attempt in range(retry):
                try:
                    self.upload_firmware_block(block_number, chunk)
                except CompletionCodeError as e:
                    if e.cc == CC_LONG_DURATION_CMD_IN_PROGRESS:
                        self.wait_for_long_duration_command(
                                constants.CMDID_HPM_UPLOAD_FIRMWARE_BLOCK,
                                timeout, interval)
                    elif (e.cc in (constants.CC_REQ_DATA_INV_LENGTH,
                                   constants.CC_REQ_DATA_FIELD_EXCEED)
                          and not block_size_accepted and block_size > 1):
                        block_size -= 1
                        block_size_reduced = True
                    else:
                        raise HpmError('upload_firmware_block '
                                       f'CC=0x{e.cc:02x}') from e
                except IpmiTimeoutError:
                    if attempt == retry - 1:
                        raise IpmiTimeoutError() from None
                    continue
                break

            if block_size_reduced:
                # send the block again with the reduced size
                continue

            block_size_accepted = True
            offset += len(chunk)
            block_number += 1
            block_number &= 0xff

    def finish_firmware_upload(self, component: int, length: int) -> Message:
        """Finish the firmware upload of a component.

        Args:
            component: The component number (0-7).
            length: The length of the uploaded firmware image in bytes.

        Returns:
            The response of the controller.

        Raises:
            CompletionCodeError: The command is still in progress (0x80) or the
                controller rejected it.
        """
        return self.send_message_by_name('FinishFirmwareUpload',
                                         component_id=component,
                                         image_length=length)

    def finish_upload_and_wait(self, component: int, length: int,
                               timeout: float = 2,
                               interval: float = 0.1) -> None:
        """Finish the firmware upload and wait until it is completed.

        Args:
            component: The component number (0-7).
            length: The length of the uploaded firmware image in bytes.
            timeout: The maximum time in seconds to wait for the command.
            interval: The interval in seconds of the status polls.

        Raises:
            HpmError: The controller rejected the command or it did not
                complete within the timeout.
        """
        try:
            rsp = self.finish_firmware_upload(component, length)
            check_rsp_completion_code(rsp)
        except CompletionCodeError as e:
            if e.cc == CC_LONG_DURATION_CMD_IN_PROGRESS:
                self.wait_for_long_duration_command(
                            constants.CMDID_HPM_FINISH_FIRMWARE_UPLOAD,
                            timeout, interval)
            else:
                raise HpmError('finish_firmware_upload '
                               f'CC=0x{e.cc:02x}') from e

    def get_upgrade_status(self) -> UpgradeStatus:
        """Get the status of the last long duration command.

        Returns:
            The command in progress and its completion code.
        """
        return UpgradeStatus(self.send_message_by_name('GetUpgradeStatus'))

    def wait_for_long_duration_command(self, expected_cmd: int, timeout: float,
                                       interval: float) -> None:
        """Wait until a long duration command is completed.

        The upgrade status is polled until the last completion code is not
        0x80 anymore. A controller that does not answer is polled again.

        Args:
            expected_cmd: The ID of the command that is waited for.
            timeout: The maximum time in seconds to wait.
            interval: The interval in seconds of the status polls.

        Raises:
            HpmError: The command completed with an error, e.g. a compare
                of a component that does not match, or it did not complete
                within the timeout.
        """
        start_time = time.time()
        while time.time() < start_time + timeout:
            try:
                status = self.get_upgrade_status()
                if status.command_in_progress is not expected_cmd \
                        and status.command_in_progress != 0x34:
                    pass
                if status.last_completion_code \
                        == CC_LONG_DURATION_CMD_IN_PROGRESS:
                    time.sleep(interval)
                elif status.last_completion_code != constants.CC_OK:
                    raise HpmError('command '
                                   f'0x{status.command_in_progress:02x} '
                                   'completed with '
                                   f'CC=0x{status.last_completion_code:02x}')
                else:
                    return
            except (IpmiTimeoutError, RetryError, OSError):
                # no answer, e.g. the controller restarts
                time.sleep(interval)
        raise HpmError(f'command 0x{expected_cmd:02x} not completed within '
                       f'{timeout} s')

    def activate_firmware(self, rollback_override: int | None = None) -> None:
        """Activate the uploaded firmware.

        Args:
            rollback_override: The rollback override policy, it is not sent if
                None.

        Raises:
            CompletionCodeError: The command is still in progress (0x80) or the
                controller rejected it.
        """
        req = create_request_by_name('ActivateFirmware')
        if rollback_override is not None:
            req.rollback_override_policy = rollback_override
        rsp = self.send_message(req)
        check_rsp_completion_code(rsp)

    def activate_firmware_and_wait(self, rollback_override: int | None = None,
                                   timeout: float = 2,
                                   interval: float = 1) -> None:
        """Activate the uploaded firmware and wait until it is completed.

        A timeout of the request is ignored, the controller may restart with
        the new firmware before it answers.

        Args:
            rollback_override: The rollback override policy, it is not sent
                if None.
            timeout: The maximum time in seconds to wait for the command.
            interval: The interval in seconds of the status polls.

        Raises:
            HpmError: The controller rejected the activation or it did not
                complete within the timeout.
        """
        try:
            self.activate_firmware(rollback_override)
        except CompletionCodeError as e:
            if e.cc == CC_LONG_DURATION_CMD_IN_PROGRESS:
                self.wait_for_long_duration_command(
                            constants.CMDID_HPM_ACTIVATE_FIRMWARE,
                            timeout, interval)
            else:
                raise HpmError(f'activate_firmware CC=0x{e.cc:02x}') from e
        except (IpmiTimeoutError, RetryError):
            # controller is in reset and flashed new firmware
            pass

    def query_selftest_results(self) -> SelfTestResult:
        """Get the results of the self test after a firmware activation.

        Returns:
            The self test result.
        """
        return SelfTestResult(
            self.send_message_by_name('QuerySelftestResults'))

    def query_rollback_status(self) -> RollbackStatus:
        """Get the status of a rollback.

        Returns:
            The rollback status.
        """
        return RollbackStatus(
            self.send_message_by_name('QueryRollbackStatus'))

    def initiate_manual_rollback(self) -> RollbackStatus:
        """Initiate a rollback to the backup firmware.

        Returns:
            The rollback status.

        Raises:
            CompletionCodeError: The command is still in progress (0x80) or the
                controller rejected it.
        """
        return RollbackStatus(
            self.send_message_by_name('InitiateManualRollback'))

    def initiate_manual_rollback_and_wait(self, timeout: float = 60,
                                          interval: float = 0.1) -> None:
        """Initiate a rollback to the backup firmware and wait for it.

        A timeout of the request is ignored, the controller may restart with
        the backup firmware before it answers.

        Args:
            timeout: The maximum time in seconds to wait for the rollback.
            interval: The interval in seconds of the status polls.

        Raises:
            HpmError: The controller rejected the rollback or it did not
                complete within the timeout.
        """
        try:
            self.initiate_manual_rollback()
        except CompletionCodeError as e:
            if e.cc == CC_LONG_DURATION_CMD_IN_PROGRESS:
                self.wait_for_long_duration_command(
                            constants.CMDID_HPM_INITIATE_MANUAL_ROLLBACK,
                            timeout, interval)
            else:
                raise HpmError('initiate_manual_rollback '
                               f'CC=0x{e.cc:02x}') from e
        except (IpmiTimeoutError, RetryError):
            # controller is in reset and flashed new firmware
            pass

    @staticmethod
    def open_upgrade_image(filename: str) -> UpgradeImage:
        """Read an upgrade image file.

        Args:
            filename: The name of the upgrade image file.

        Returns:
            The upgrade image.

        Raises:
            HpmError: The file is no valid HPM.1 upgrade image.
        """
        return UpgradeImage(filename)

    @staticmethod
    def get_upgrade_version_from_file(filename: str) -> VersionField | None:
        """Return the firmware version of an upgrade image file.

        Args:
            filename: The name of the upgrade image file.

        Returns:
            The version of the first firmware image, None if the image has no
            firmware image.

        Raises:
            HpmError: The file is no valid HPM.1 upgrade image.
        """
        image = UpgradeImage(filename)
        for action in image.actions:
            if isinstance(action, UpgradeActionRecordUploadForUpgrade):
                return action.firmware_version
        return None

    @staticmethod
    def _do_upgrade_action_backup(image: UpgradeImage) -> None:
        for action in image.actions:
            if isinstance(action, UpgradeActionRecordBackup):
                pass

    @staticmethod
    def _do_upgrade_action_prepare(image: UpgradeImage) -> None:
        for action in image.actions:
            if isinstance(action, UpgradeActionRecordPrepare):
                print("do ACTION_PREPARE_COMPONENT")

    @staticmethod
    def _do_upgrade_action_upload(image: UpgradeImage) -> None:
        for action in image.actions:
            if isinstance(action, UpgradeActionRecordUploadForUpgrade):
                print("do ACTION_UPLOAD_FOR_UPGRADE")

    def preparation_stage(self, image: UpgradeImage) -> None:
        """Check that an upgrade image matches the controller.

        The device ID, manufacturer ID and product ID of the image have to
        match the controller, and at least one component of the image has to
        be present on the controller.

        Args:
            image: The upgrade image.

        Raises:
            HpmError: The image does not match the controller.
        """
        ####################################################
        # match device ID, manfuacturer ID, etc.
        device_id = self.get_device_id()

        header = image.header

        if header.device_id != device_id.device_id:
            raise HpmError(f'Device ID: image=0x{header.device_id:x} '
                           f'device=0x{device_id.device_id:x}')
        if header.manufacturer_id != device_id.manufacturer_id:
            raise HpmError('Manufacturer ID: '
                           f'image=0x{header.manufacturer_id:x} '
                           f'device=0x{device_id.manufacturer_id:x}')
        if header.product_id != device_id.product_id:
            raise HpmError(f'Product ID: image=0x{header.product_id:x} '
                           f'device=0x{device_id.product_id:x}')

        # tbd check version

        ####################################################
        # compare current revision with upgrade image earliest comp rev
        targetCap = self.get_target_upgrade_capabilities()
        # tbd check version

        ####################################################
        # Match IPM Controller capabilities with Upgrade Image capabilities
        support = False
        for imageComponent in header.components:
            if imageComponent in targetCap.components:
                support = True

        if support is not True:
            raise HpmError('no supported component in image')

    def upgrade_stage(self, image: UpgradeImage, component: int,
                      compare: bool = False) -> None:
        """Perform the action records of the image for the component.

        With ``compare`` the firmware image is uploaded for comparison with
        the active copy of the component, the backup and prepare actions
        are skipped. The long duration commands are waited for up to the
        upgrade timeout of the controller.

        Args:
            image: The upgrade image.
            component: The component number (0-7).
            compare: Compare the firmware instead of upgrading it.

        Raises:
            HpmError: The controller rejected an action or did not complete
                it within its upgrade timeout.
        """
        timeout = self.get_target_upgrade_capabilities().upgrade_timeout
        if timeout == 0:
            # no timeout reported, keep the default of the *_and_wait methods
            timeout = 2
        for action in image.actions:
            if action.components is None \
                    or action.components & (1 << component) == 0:
                continue
            if isinstance(action, UpgradeActionRecordUploadForUpgrade):
                if compare:
                    upgrade_action = ACTION_UPLOAD_FOR_COMPARE
                else:
                    upgrade_action = ACTION_UPLOAD_FOR_UPGRADE
            elif compare:
                continue
            elif isinstance(action, UpgradeActionRecordBackup):
                upgrade_action = ACTION_BACKUP_COMPONENT
            else:
                upgrade_action = ACTION_PREPARE_COMPONENT
            self.initiate_upgrade_action_and_wait(1 << component,
                                                  upgrade_action,
                                                  timeout=timeout)
            if isinstance(action, UpgradeActionRecordUploadForUpgrade):
                assert action.firmware_image_data is not None
                assert action.firmware_length is not None
                self.upload_binary(action.firmware_image_data)
                self.finish_upload_and_wait(component, action.firmware_length,
                                            timeout=timeout)

    def _activation_state_do_self_testing(self) -> None:
        pass

    def wait_until_new_firmware_comes_up(self, timeout: float,
                                         interval: float) -> None:
        """Wait until the controller answers again after the activation.

        An answer after the controller was not accessible is from the new
        firmware, before it may still be the old one. A controller that
        restarts between two polls is never seen inaccessible: its upgrade
        status first names Activate Firmware as the last long duration
        command, the restarted firmware knows nothing of the activation and
        names another one. If neither is seen, wait until the timeout.

        Args:
            timeout: The maximum time in seconds to wait.
            interval: The interval in seconds of the polls.
        """
        was_inaccessible = False
        saw_activation = False
        start_time = time.time()
        while time.time() < start_time + timeout:
            try:
                status = self.get_upgrade_status()
                self.get_device_id()
            except (IpmiTimeoutError, RetryError, OSError):
                was_inaccessible = True
                time.sleep(interval)
                continue
            if was_inaccessible:
                break
            if (status.command_in_progress ==
                    constants.CMDID_HPM_ACTIVATE_FIRMWARE):
                saw_activation = True
            elif saw_activation:
                # restarted between the polls
                break
            time.sleep(interval)
        time.sleep(5)

    def activation_stage(self, image: UpgradeImage, component: int) -> None:
        """Activate the uploaded firmware and wait until it comes up.

        Args:
            image: The upgrade image, its inaccessibility timeout is the time
                to wait for the new firmware.
            component: The component number (0-7), it is not used.

        Raises:
            HpmError: The controller rejected the activation.
        """
        # the image header gives the timeout in 5 second units
        timeout = image.header.inaccessibility_timeout * TARGET_TIMEOUT_UNIT
        self.activate_firmware_and_wait(timeout=timeout, interval=1)
        self.wait_until_new_firmware_comes_up(timeout, 1)
        self._activation_state_do_self_testing()

    @staticmethod
    def _check_component_in_image(image: UpgradeImage,
                                  component: int) -> None:
        if component not in image.header.components:
            raise HpmError(f'component={component:d} not in image (image '
                           f'components: {image.header.components})')

    def install_component_from_image(self, image: UpgradeImage,
                                     component: int) -> None:
        """Install a component of an upgrade image.

        An upgrade in progress is aborted, the image is checked against the
        controller (:meth:`preparation_stage`), the actions of the image are
        performed for the component (:meth:`upgrade_stage`) and the new
        firmware is activated (:meth:`activation_stage`).

        Args:
            image: The upgrade image.
            component: The component number (0-7).

        Raises:
            HpmError: The component is not in the image, the image does not
                match the controller or the controller rejected a command.
        """
        self._check_component_in_image(image, component)
        self.abort_firmware_upgrade()
        self.preparation_stage(image)
        self.upgrade_stage(image, component)
        self.activation_stage(image, component)

    def install_component_from_file(self, filename: str, component: int) -> None:
        """Install a component of an upgrade image file.

        See :meth:`install_component_from_image`.

        Args:
            filename: The name of the upgrade image file.
            component: The component number (0-7).

        Raises:
            HpmError: The file is no valid upgrade image, the component is not
                in the image, the image does not match the controller or the
                controller rejected a command.
        """
        image = UpgradeImage(filename)
        self.install_component_from_image(image, component)

    def compare_component_from_image(self, image: UpgradeImage,
                                     component: int) -> None:
        """Compare the firmware of the image with the active copy.

        A mismatch is reported by the Finish Firmware Upload command.

        Args:
            image: The upgrade image.
            component: The component number (0-7).

        Raises:
            HpmError: The component is not in the image, the image does not
                match the controller, the controller rejected a command or
                the firmware does not match.
        """
        self._check_component_in_image(image, component)
        self.abort_firmware_upgrade()
        self.preparation_stage(image)
        self.upgrade_stage(image, component, compare=True)

    def compare_component_from_file(self, filename: str,
                                    component: int) -> None:
        """Compare the firmware of an upgrade image file with the active copy.

        See :meth:`compare_component_from_image`.

        Args:
            filename: The name of the upgrade image file.
            component: The component number (0-7).

        Raises:
            HpmError: The file is no valid upgrade image, the component is not
                in the image, the image does not match the controller, the
                controller rejected a command or the firmware does not match.
        """
        image = UpgradeImage(filename)
        self.compare_component_from_image(image, component)


class UpgradeStatus(State):
    """The status of the last long duration command.

    Attributes:
        command_in_progress (int): The ID of the command in progress.
        last_completion_code (int): The completion code of the last
            command, 0x80 while it is in progress.
    """

    def _from_response(self, rsp: Message) -> None:
        self.command_in_progress = rsp.command_in_progress
        self.last_completion_code = rsp.last_completion_code

    def __str__(self) -> str:
        """Return the command ID and the completion code."""
        string = []
        string.append(f"cmd=0x{self.command_in_progress:02x} "
                      f"cc=0x{self.last_completion_code:02x}")
        return "\n".join(string)


class TargetUpgradeCapabilities(State):
    """The upgrade capabilities of the controller.

    Attributes:
        version (int): The HPM.1 version.
        global_capabilities (int): The IPMC global capabilities byte.
        capabilities (list[str]): The names of the global capabilities that
            are set, from :data:`TARGET_CAPABILITIES`, e.g.
            ``'self_test'`` or ``'manual_rollback'``.
        upgrade_timeout (int): The maximum completion time of the long
            duration commands in seconds.
        selftest_timeout (int): The maximum time of the self-test in
            seconds, 0 without self-test.
        rollback_timeout (int): The maximum time of a rollback in seconds,
            0 without rollback.
        inaccessibility_timeout (int): The maximum time the controller might
            not respond in seconds, 0 if it is always accessible.
        components (list[int]): The numbers of the components of the
            controller.
    """

    def _from_response(self, rsp: Message) -> None:
        self.version = rsp.hpm_1_version
        self.global_capabilities = int(rsp.capabilities)
        self.capabilities = [name for field, name in TARGET_CAPABILITIES
                             if getattr(rsp.capabilities, field)]
        self.upgrade_timeout = rsp.timeout.upgrade * TARGET_TIMEOUT_UNIT
        self.selftest_timeout = rsp.timeout.selftest * TARGET_TIMEOUT_UNIT
        self.rollback_timeout = rsp.timeout.rollback * TARGET_TIMEOUT_UNIT
        self.inaccessibility_timeout = (rsp.timeout.inaccessibility
                                        * TARGET_TIMEOUT_UNIT)
        self.components = []
        for i in range(8):
            if rsp.component_present & (1 << i):
                self.components.append(i)

    def __str__(self) -> str:
        """Return the capabilities as multi-line string."""
        string = []
        string.append("Target Upgrade Capabilities")
        string.append(f" HPM.1 version: {self.version}")
        string.append(f" Capabilities: {', '.join(self.capabilities)}")
        string.append(f" Upgrade timeout: {self.upgrade_timeout} s")
        string.append(f" Self-test timeout: {self.selftest_timeout} s")
        string.append(f" Rollback timeout: {self.rollback_timeout} s")
        string.append(" Inaccessibility timeout: "
                      f"{self.inaccessibility_timeout} s")
        string.append(f" Components: {self.components}")
        return "\n".join(string)


codecs.register(bcd_search)


class ComponentProperty:
    """Base class of the properties of a component.

    The properties are decoded by :meth:`from_data`.
    """

    def __init__(self, data: Sequence[int] | None = None) -> None:
        """Decode the property.

        Args:
            data: The property data of the response. Nothing is decoded if
                it is None or empty.
        """
        if (data):
            self._from_rsp_data(data)

    def _from_rsp_data(self, data: Sequence[int]) -> None:
        raise NotImplementedError()

    @staticmethod
    def from_data(component_id: int,
                  data: str | Sequence[int]) -> ComponentProperty | None:
        """Decode a property with the class for its property ID.

        Args:
            component_id: The property ID, one of the ``PROPERTY_*``
                constants.
            data: The property data of the response.

        Returns:
            The decoded property, None for an unknown property ID.

        Raises:
            NotImplementedError: The property is an OEM property.
        """
        if isinstance(data, str):
            data = [ord(c) for c in data]

        if component_id is PROPERTY_GENERAL_PROPERTIES:
            return ComponentPropertyGeneral(data)
        elif component_id is PROPERTY_CURRENT_VERSION:
            return ComponentPropertyCurrentVersion(data)
        elif component_id is PROPERTY_DESCRIPTION_STRING:
            return ComponentPropertyDescriptionString(data)
        elif component_id is PROPERTY_ROLLBACK_VERSION:
            return ComponentPropertyRollbackVersion(data)
        elif component_id is PROPERTY_DEFERRED_VERSION:
            return ComponentPropertyDeferredVersion(data)
        elif component_id in PROPERTY_OEM:
            raise NotImplementedError
        return None


class ComponentPropertyGeneral(ComponentProperty):
    """The general properties of a component.

    The ``*_MASK`` constants are the bits of the general properties.

    Attributes:
        general (list[str]): The rollback support
            (``'rollback_backup_not_supported'``, ``'rollback_is_supported'``
            or ``'reserved'``) and the supported features
            (``'preparation'``, ``'comparison'``, ``'deferred_activation'``
            and ``'payload_cold_reset_required'``).
    """

    ROLLBACK_SUPPORT_MASK = 0x03
    PREPARATION_SUPPORT_MASK = 0x04
    COMPARISON_SUPPORT_MASK = 0x08
    DEFERRED_ACTIVATION_SUPPORT_MASK = 0x10
    PAYLOAD_COLD_RESET_REQ_SUPPORT_MASK = 0x20

    def _from_rsp_data(self, data: Sequence[int]) -> None:
        support = []
        cap = data[0]

        if cap & self.ROLLBACK_SUPPORT_MASK == 0:
            support.append('rollback_backup_not_supported')
        elif cap & self.ROLLBACK_SUPPORT_MASK == 1:
            support.append('rollback_is_supported')
        elif cap & self.ROLLBACK_SUPPORT_MASK == 2:
            support.append('rollback_is_supported')
        elif cap & self.ROLLBACK_SUPPORT_MASK == 3:
            support.append('reserved')

        if cap & self.PREPARATION_SUPPORT_MASK:
            support.append('preparation')
        if cap & self.COMPARISON_SUPPORT_MASK:
            support.append('comparison')
        if cap & self.DEFERRED_ACTIVATION_SUPPORT_MASK:
            support.append('deferred_activation')
        if cap & self.PAYLOAD_COLD_RESET_REQ_SUPPORT_MASK:
            support.append('payload_cold_reset_required')

        self.general = support

    def __str__(self) -> str:
        """Return the name and the value of the property."""
        return f"General: {', '.join(self.general)}"


class ComponentPropertyCurrentVersion(ComponentProperty):
    """The version of the active firmware of a component.

    Attributes:
        version (VersionField): The firmware version.
    """

    def _from_rsp_data(self, data: Sequence[int]) -> None:
        self.version = VersionField(data)

    def __str__(self) -> str:
        """Return the name and the value of the property."""
        return f'Current version: {self.version.version_to_string(True)}'


class ComponentPropertyDescriptionString(ComponentProperty):
    """The description string of a component.

    Attributes:
        description (str): The description.
    """

    def _from_rsp_data(self, data: Sequence[int]) -> None:
        descr = py3dec_unic_bytes_fix(py3_array_tobytes(array('B', data)))
        # strip '\x00'
        descr = descr.replace('\0', '')
        self.description = descr

    def __str__(self) -> str:
        """Return the name and the value of the property."""
        return f'Description: {self.description}'


class _ComponentPropertyOptionalVersion(ComponentProperty):
    """Base class of the versions of a firmware copy that may not exist.

    The version 7Fh.FFh stands for no such copy (HPM.1 REQ 3.36 and 3.38).

    Attributes:
        version (VersionField): The firmware version.
        available (bool): Whether the copy exists, False for 7Fh.FFh.
    """

    NAME = ''

    def _from_rsp_data(self, data: Sequence[int]) -> None:
        self.version = VersionField(data)
        self.available = not (self.version.major == 0x7f
                              and self.version.minor == 0xff)

    def __str__(self) -> str:
        """Return the name and the value of the property."""
        value = (self.version.version_to_string(True) if self.available
                 else 'none')
        return f'{self.NAME}: {value}'


class ComponentPropertyRollbackVersion(_ComponentPropertyOptionalVersion):
    """The version of the backup firmware of a component.

    A rollback restores the backup firmware. ``available`` is False if
    there is no backup copy.
    """

    NAME = 'Rollback version'


class ComponentPropertyDeferredVersion(_ComponentPropertyOptionalVersion):
    """The version of the uploaded firmware that is not activated yet.

    ``available`` is False if no firmware is pending activation.
    """

    NAME = 'Deferred version'


class ComponentPropertyOem(ComponentProperty):
    """An OEM property of a component.

    Attributes:
        oem_data (Sequence[int]): The property data.
    """

    def _from_rsp_data(self, data: Sequence[int]) -> None:
        self.oem_data = data

    def __str__(self) -> str:
        """Return the name and the value of the property."""
        return f"OEM data: {bytes(self.oem_data).hex(' ')}"


class SelfTestResult(State):
    """The result of the self test after a firmware activation.

    The failure flags are 1 if the failure is reported. The first four
    flags are only meaningful if the status is
    ``CORRUPTED_OR_INACCESSIBLE_DATA_OR_DEVICES``, for any other status
    they are 0.

    Attributes:
        status (int): The self test result, 0x55 if no error was found,
            0x57 (``CORRUPTED_OR_INACCESSIBLE_DATA_OR_DEVICES``) if data or
            devices are corrupted or inaccessible.
        fail_sel (int): The SEL device cannot be accessed.
        fail_sdrr (int): The SDR repository cannot be accessed.
        fail_bmc_fru (int): The BMC FRU device cannot be accessed.
        fail_ipmb (int): The IPMB signal lines do not respond.
        fail_sdrr_empty (int): The SDR repository is empty.
        fail_bmc_fru_interanl_area (int): The internal use area of the BMC
            FRU is corrupted.
        fail_bootblock (int): The boot block firmware is corrupted.
        fail_mc (int): The operational firmware is corrupted.
    """

    CORRUPTED_OR_INACCESSIBLE_DATA_OR_DEVICES = 0x57

    def _from_response(self, rsp: Message) -> None:
        self.status = rsp.selftest_result_1

        result2 = rsp.selftest_result_2

        if self.status == self.CORRUPTED_OR_INACCESSIBLE_DATA_OR_DEVICES:
            self.fail_sel = (result2 & 0x80) >> 7
            self.fail_sdrr = (result2 & 0x40) >> 6
            self.fail_bmc_fru = (result2 & 0x20) >> 5
            self.fail_ipmb = (result2 & 0x10) >> 4
        else:
            self.fail_sel = 0
            self.fail_sdrr = 0
            self.fail_bmc_fru = 0
            self.fail_ipmb = 0
        self.fail_sdrr_empty = (result2 & 0x08) >> 3
        self.fail_bmc_fru_interanl_area = (result2 & 0x04) >> 2
        self.fail_bootblock = (result2 & 0x02) >> 1
        self.fail_mc = (result2 & 0x01) >> 0


class RollbackStatus:
    """The status of a rollback.

    Attributes:
        percent_complete (int): The estimated completion in percent, only
            set if the controller reports it.
    """

    def __init__(self, rsp: Message | None = None) -> None:
        """Decode the response.

        Args:
            rsp: The response of Query Rollback Status or Initiate Manual
                Rollback. Nothing is decoded if it is None.
        """
        if rsp:
            self._from_rsp(rsp)

    def _from_rsp(self, rsp: Message) -> None:
        # the Initiate Manual Rollback response has no completion estimate
        if getattr(rsp, 'completion_estimate', None):
            self.percent_complete = rsp.completion_estimate


image_header = collections.namedtuple('image_header',
                                      ['field_name', 'format', 'start', 'len'])


class UpgradeImageHeaderRecord:
    """The header of an upgrade image.

    Attributes:
        signature (bytes): The signature ``PICMGFWU``.
        manufacturer_id (int): The manufacturer ID.
        manufacturer_name (str | None): The name of a well known
            manufacturer, see :func:`pyipmi.constants.manufacturer_name`.
            None for other manufacturers.
        components (list[int]): The numbers of the components in the image.
        earliest_compatible_revision (VersionField): The earliest firmware
            revision the image is compatible with.
        firmware_revision (VersionField): The firmware revision of the
            image.
        oem_data (bytes): The OEM data, only set if present.
        checksum (int): The header checksum, it is not verified.
        length (int): The length of the header in bytes.

    A header is decoded from the image data, or created with :meth:`create`
    and encoded with :meth:`to_data`.
    """

    FORMAT = [
        image_header('format_version', 'B', 8, 1),
        image_header('device_id', 'B', 9, 1),
        image_header('product_id', '<H', 13, 2),
        image_header('time', '<L', 15, 4),
        image_header('capabilities', 'B', 19, 1),
        image_header('selftest_timeout', 'B', 21, 1),
        image_header('rollback_timeout', 'B', 22, 1),
        image_header('inaccessibility_timeout', 'B', 23, 1),
        image_header('earliest_compatible_revision', '<H', 24, 2),
        image_header('oem_data_length', '<H', 32, 2),
    ]

    # the FORMAT fields, set by `_from_data()`
    #: The format version of the image.
    format_version: int
    #: The device ID of the controller the image is for.
    device_id: int
    #: The product ID of the controller the image is for.
    product_id: int
    #: The creation time of the image.
    time: int
    #: The image capabilities flags.
    capabilities: int
    #: The self test timeout.
    selftest_timeout: int
    #: The rollback timeout.
    rollback_timeout: int
    #: The time the controller is inaccessible during the activation.
    inaccessibility_timeout: int
    #: The length of the OEM data in bytes.
    oem_data_length: int

    def __init__(self, data: bytes | None = None) -> None:
        """Decode the header.

        Args:
            data: The upgrade image data, starting with the header. Nothing
                is decoded if it is None or empty.

        Raises:
            HpmError: The data has no HPM.1 signature.
        """
        for a in self.FORMAT:
            setattr(self, a.field_name, None)
        if data:
            self._from_data(data)

    SIGNATURE = b'PICMGFWU'

    def _from_data(self, data: bytes) -> None:
        self.signature = data[0:8]
        if self.signature != self.SIGNATURE:
            raise HpmError("no HPM.1 upgrade image (invalid signature "
                           f"{bytes(self.signature).hex(' ')})")

        for a in self.FORMAT:
            setattr(self, a.field_name, struct.unpack(
                    a.format, data[a.start:a.start+a.len])[0])

        if isinstance(data, str):
            data = [ord(c) for c in data]

        self.manufacturer_id = data[10] | data[11] << 8 | data[12] << 16
        self.manufacturer_name = manufacturer_name(self.manufacturer_id)
        self.components: list[int] = []
        for i in range(8):
            if data[20] & (1 << i):
                self.components.append(i)
        self.earliest_compatible_revision = \
            VersionField(data[24:24 + VersionField.VERSION_FIELD_LEN])
        self.firmware_revision = \
            VersionField(data[26:26 + VersionField.VERSION_WITH_AUX_FIELD_LEN])

        if self.oem_data_length:
            self.oem_data = data[34:34 + self.oem_data_length]
        # XXX checksum check
        self.checksum = data[34 + self.oem_data_length]
        self.length = 34 + self.oem_data_length+1

    @classmethod
    def create(cls, device_id: int, manufacturer_id: int, product_id: int,
               components: Sequence[int], firmware_revision: VersionField,
               earliest_compatible_revision: VersionField | None = None,
               capabilities: int = 0, selftest_timeout: int = 0,
               rollback_timeout: int = 0, inaccessibility_timeout: int = 0,
               oem_data: bytes = b'', timestamp: int | None = None,
               format_version: int = 0) -> UpgradeImageHeaderRecord:
        """Create the header of an upgrade image.

        Args:
            device_id: The device ID of the controller (Get Device ID).
            manufacturer_id: The manufacturer ID of the controller.
            product_id: The product ID of the controller.
            components: The numbers of the components (0-7) in the image.
            firmware_revision: The firmware revision of the image, with
                the auxiliary revision.
            earliest_compatible_revision: The earliest firmware revision the
                image is compatible with, 0.0 by default.
            capabilities: The image capabilities, ``IMAGE_CAPABILITY_*``.
            selftest_timeout: The self test timeout, in 5 second units.
            rollback_timeout: The rollback timeout, in 5 second units.
            inaccessibility_timeout: The time the controller is not
                accessible during the activation, in 5 second units.
            oem_data: The OEM data.
            timestamp: The creation time in seconds since the epoch, now by
                default.
            format_version: The format version of the header.

        Returns:
            The header, decoded from its data.

        Raises:
            ValueError: A value is out of range.
        """
        header = cls()
        header.format_version = format_version
        header.device_id = device_id
        header.manufacturer_id = manufacturer_id
        header.product_id = product_id
        header.time = int(time.time()) if timestamp is None else timestamp
        header.capabilities = capabilities
        header.components = list(components)
        header.selftest_timeout = selftest_timeout
        header.rollback_timeout = rollback_timeout
        header.inaccessibility_timeout = inaccessibility_timeout
        header.earliest_compatible_revision = (
            earliest_compatible_revision or VersionField.create(0, 0))
        header.firmware_revision = firmware_revision
        header.oem_data = oem_data
        return cls(header.to_data())

    def to_data(self) -> bytes:
        """Encode the header with its checksum.

        Raises:
            ValueError: A value is out of range.
        """
        if any(not 0 <= n <= 7 for n in self.components):
            raise ValueError(f'invalid components {self.components}, not 0 '
                             'to 7')
        mask = 0
        for number in self.components:
            mask |= 1 << number
        earliest = self.earliest_compatible_revision.to_data()
        if len(earliest) != VersionField.VERSION_FIELD_LEN:
            raise ValueError('the earliest compatible revision has no '
                             'auxiliary revision')
        revision = self.firmware_revision.to_data()
        if len(revision) == VersionField.VERSION_FIELD_LEN:
            revision += bytes(4)
        oem_data = bytes(getattr(self, 'oem_data', b''))
        if not 0 <= self.manufacturer_id <= 0xffffff:
            raise ValueError(f'invalid manufacturer ID {self.manufacturer_id}')
        try:
            data = (self.SIGNATURE
                    + struct.pack('<BB', self.format_version, self.device_id)
                    + self.manufacturer_id.to_bytes(3, 'little')
                    + struct.pack('<HLBBBBB', self.product_id, self.time,
                                  self.capabilities, mask,
                                  self.selftest_timeout, self.rollback_timeout,
                                  self.inaccessibility_timeout)
                    + earliest + revision
                    + struct.pack('<H', len(oem_data)) + oem_data)
        except struct.error as e:
            raise ValueError(f'invalid upgrade image header: {e}') from e
        return data + bytes((_zero_checksum(data),))

    def __str__(self) -> str:
        """Return the header fields as multi-line string."""
        string = []
        string.append("HPM Upgrade Image header")
        string.append(f" Signature:        {self.signature.decode()}")
        string.append(f" Format Version:   {self.format_version}")
        string.append(f" Device ID:        {self.device_id}")
        manufacturer = f'{self.manufacturer_id:d}'
        if self.manufacturer_name is not None:
            manufacturer += f' = {self.manufacturer_name}'
        string.append(f" Manufacturer:     {manufacturer}")
        string.append(f" Product ID:       {self.product_id}")
        string.append(f" Time:             {self.time}")
        string.append(f" Image Cap:        0x{self.capabilities:02x}")
        string.append(f" Components:       {self.components}")
        string.append(f" Selftest Timeout: {self.selftest_timeout}")
        string.append(f" Rollback Timeout: {self.rollback_timeout}")
        string.append(f" Inacc. Timeout:   {self.inaccessibility_timeout}")
        string.append(" Earliest comp.:   "
                      f"{self.earliest_compatible_revision}")
        string.append(" firmware Revision:"
                      f"{self.firmware_revision.version_to_string(True)}")
        string.append(f" OEM data len:     {self.oem_data_length}")
        return "\n".join(string)


class UpgradeActionRecord:
    """An action record of an upgrade image.

    The action records are decoded by :meth:`create_from_data`. ``ACTIONS``
    are the names of the action types. The attributes are None if no data
    is decoded.

    Attributes:
        action (int | None): The action type, one of the ``IMAGE_ACTION_*``
            constants.
        action_type (int | None): The action type, same as ``action``.
        components (int | None): Bit mask of the components the action
            applies to, bit n selects component n.
        checksum (int | None): The record header checksum, it is not
            verified.
        length (int): The length of the record in bytes.

    The records of the action types are created with the ``create()``
    method of their classes and encoded with :meth:`to_data`.
    """

    #: The action type of the record class.
    ACTION_TYPE: int | None = None

    ACTIONS = (
        "Backup Components",
        "Prepare Components",
        "Upload Firmware Image",
    )

    HEADER_LENGTH = 3

    def __init__(self, data: bytes | None = None) -> None:
        """Decode the record header.

        Args:
            data: The image data, starting with the action record. Nothing
                is decoded if it is None or empty.
        """
        self.action_type = None
        self.action = None
        self.components = None
        self.checksum = None
        self.length = self.HEADER_LENGTH
        if data:
            (self.action, self.components, self.checksum) \
                = struct.unpack('BBB', data[0:3])
            self.action_type = self.action

    @staticmethod
    def create_from_data(data: bytes) -> UpgradeActionRecord:
        """Decode an action record with the class for its action type.

        Args:
            data: The image data, starting with the action record.

        Returns:
            The decoded action record.

        Raises:
            HpmError: The action type is not supported or the firmware image of
                an upload action is truncated.
        """
        action_type = array('B', data)[0]
        if action_type == IMAGE_ACTION_BACKUP_COMPONENTS:
            return UpgradeActionRecordBackup(data)
        elif action_type == IMAGE_ACTION_PREPARE_COMPONENTS:
            return UpgradeActionRecordPrepare(data)
        elif action_type == IMAGE_ACTION_UPLOAD_FIRMWARE_IMAGE:
            return UpgradeActionRecordUploadForUpgrade(data)
        else:
            raise HpmError('unsupported ActionRecord type '
                           f'0x{action_type:02x}')

    @classmethod
    def create(cls, components: int) -> UpgradeActionRecord:
        """Create an action record for the components.

        Args:
            components: Bit mask of the components, bit n selects component
                n.

        Raises:
            ValueError: The class has no action type or the mask is
                invalid.
        """
        if cls.ACTION_TYPE is None:
            raise ValueError(f'{cls.__name__} has no action type')
        record = cls()
        record.action = cls.ACTION_TYPE
        record.components = components
        return cls(record.to_data())

    def _header_data(self) -> bytes:
        if self.action is None or self.components is None:
            raise ValueError('the action record has no action')
        if not 0 < self.components <= 0xff:
            raise ValueError(f'invalid components 0x{self.components:x}')
        data = bytes((self.action, self.components))
        return data + bytes((_zero_checksum(data),))

    def to_data(self) -> bytes:
        """Encode the action record with its checksum."""
        return self._header_data()

    def __str__(self) -> str:
        """Return the action type and the components."""
        assert self.action is not None and self.components is not None
        string = []
        string.append(f"Action Record Type: 0x{self.action:x} "
                      f"({self.ACTIONS[self.action]}) ")
        string.append(f" Components: 0x{self.components:02x}")
        return "\n".join(string)


class UpgradeActionRecordBackup(UpgradeActionRecord):
    """The Backup Components action record."""

    ACTION_TYPE = IMAGE_ACTION_BACKUP_COMPONENTS


class UpgradeActionRecordPrepare(UpgradeActionRecord):
    """The Prepare Components action record."""

    ACTION_TYPE = IMAGE_ACTION_PREPARE_COMPONENTS


class UpgradeActionRecordUploadForUpgrade(UpgradeActionRecord):
    """Upload Firmware Image action record.

    The action header is followed by the firmware version (6 bytes), the
    description string (21 bytes), the firmware length (4 bytes) and the
    firmware image. The image is uploaded for upgrade or for compare,
    this is selected by the Initiate Upgrade Action command.

    Attributes:
        firmware_version (VersionField | None): The firmware version.
        firmware_description_string (str | None): The firmware description.
        firmware_length (int | None): The length of the firmware image in
            bytes.
        firmware_image_data (bytes | None): The firmware image.
    """

    ACTION_TYPE = IMAGE_ACTION_UPLOAD_FIRMWARE_IMAGE

    def __init__(self, data: bytes | None = None) -> None:
        """Decode the action record.

        Args:
            data: The image data, starting with the action record. Nothing
                is decoded if it is None or empty.

        Raises:
            HpmError: The firmware image is truncated.
        """
        UpgradeActionRecord.__init__(self, data)
        self.firmware_version = None
        self.firmware_description_string = None
        self.firmware_length = None
        self.firmware_image_data = None
        if data:
            self.firmware_version = \
                VersionField(
                    data[3:3 + VersionField.VERSION_WITH_AUX_FIELD_LEN])
            # strip the '\x00' padding
            self.firmware_description_string \
                = py3dec_unic_bytes_fix(data[9:30]).rstrip('\0')
            self.firmware_length = struct.unpack('<L', data[30:34])[0]
            self.firmware_image_data = data[34:(34 + self.firmware_length)]
            if len(self.firmware_image_data) != self.firmware_length:
                raise HpmError('upload action record: firmware image '
                               f'truncated ({len(self.firmware_image_data):d} '
                               f'of {self.firmware_length:d} bytes)')
            self.length += 31 + self.firmware_length

    @classmethod
    def create(cls, components: int,
               firmware_version: VersionField | None = None,
               description: str = '',
               firmware_image_data: bytes = b'') -> UpgradeActionRecord:
        """Create an Upload Firmware Image action record.

        Args:
            components: Bit mask of the component, bit n selects component
                n; the image is uploaded for each selected component.
            firmware_version: The version of the firmware, with the
                auxiliary revision.
            description: The description of the firmware, up to 21
                characters.
            firmware_image_data: The firmware image.

        Raises:
            ValueError: A value is invalid.
        """
        if firmware_version is None:
            raise ValueError('the upload action record needs a firmware '
                             'version')
        record = cls()
        record.action = cls.ACTION_TYPE
        record.components = components
        record.firmware_version = firmware_version
        record.firmware_description_string = description
        record.firmware_image_data = bytes(firmware_image_data)
        return cls(record.to_data())

    def to_data(self) -> bytes:
        """Encode the action record with the firmware image."""
        if self.firmware_version is None or self.firmware_image_data is None:
            raise ValueError('the upload action record has no firmware')
        version = self.firmware_version.to_data()
        if len(version) == VersionField.VERSION_FIELD_LEN:
            version += bytes(4)
        try:
            description = (self.firmware_description_string
                           or '').encode('latin-1')
        except UnicodeEncodeError as e:
            raise ValueError(f'invalid description: {e}') from e
        if len(description) > IMAGE_DESCRIPTION_LENGTH:
            raise ValueError(
                f'the description {self.firmware_description_string!r} is '
                f'longer than {IMAGE_DESCRIPTION_LENGTH} characters')
        image = bytes(self.firmware_image_data)
        return (self._header_data() + version
                + description.ljust(IMAGE_DESCRIPTION_LENGTH, b'\0')
                + struct.pack('<L', len(image)) + image)

    def __str__(self) -> str:
        """Return the action record fields as multi-line string."""
        string = [UpgradeActionRecord.__str__(self)]
        assert self.firmware_version is not None
        string.append(" Firmware Version: "
                      f"{self.firmware_version.version_to_string(True)}")
        string.append(f" Description:      {self.firmware_description_string}")
        string.append(f" Firmware Length:  {self.firmware_length}")
        return "\n".join(string)


class ImageChecksumRecord:
    """The MD5 checksum at the end of an upgrade image.

    Attributes:
        data (bytes): The checksum.
    """

    def __init__(self, data: bytes | None = None) -> None:
        """Decode the checksum record.

        Args:
            data: The image data, starting with the checksum. Nothing is
                decoded if it is None or empty.
        """
        if data:
            self._from_data(data)

    def _from_data(self, data: bytes) -> None:
        self.data = data[0:16]


HPM_IMAGE_CHECKSUM_SIZE = 16


def _zero_checksum(data: bytes) -> int:
    """Return the checksum that makes the sum of the data zero."""
    return -sum(data) & 0xff


class UpgradeImage:
    """An HPM.1 upgrade image.

    An image is read from a file, decoded with :meth:`from_data` or created
    with :meth:`create`, and written with :meth:`write`.

    Attributes:
        header (UpgradeImageHeaderRecord): The image header.
        checksum (ImageChecksumRecord): The MD5 checksum of the image.
    """

    def __init__(self, filename: str | None = None) -> None:
        """Read an upgrade image file.

        Args:
            filename: The name of the upgrade image file. Nothing is read if
                it is None or empty.

        Raises:
            HpmError: The file is no HPM.1 upgrade image, an action record
                is invalid or the MD5 checksum is wrong.
            OSError: The file cannot be read.
        """
        #: The action records of the image.
        self.actions: list[UpgradeActionRecord] = []

        if filename:
            self._from_file(filename)

    def __str__(self) -> str:
        """Return an empty string, the image is not formatted yet."""
        string: list[str] = []
        return "\n".join(string)

    def _check_md5_sum(self, filedata: bytes) -> None:
        self.checksum_actual = hashlib.md5(
            filedata[:-HPM_IMAGE_CHECKSUM_SIZE]).digest()
        self.checksum_expected = filedata[-HPM_IMAGE_CHECKSUM_SIZE:]
        if self.checksum_actual != self.checksum_expected:
            raise HpmError('image MD5 checksum mismatch')

    @classmethod
    def from_data(cls, data: bytes) -> UpgradeImage:
        """Decode an upgrade image.

        Raises:
            HpmError: The data is no HPM.1 upgrade image, an action record is
                invalid or the MD5 checksum is wrong.
        """
        image = cls()
        image._from_data(bytes(data))
        return image

    @classmethod
    def create(cls, header: UpgradeImageHeaderRecord,
               actions: Sequence[UpgradeActionRecord]) -> UpgradeImage:
        """Create an upgrade image from the header and the action records.

        The actions are performed in their order, e.g. a prepare action
        before the upload actions. The MD5 checksum is calculated.

        Args:
            header: The header, see :meth:`UpgradeImageHeaderRecord.create`.
            actions: The action records, see the ``create()`` methods of
                the action record classes.

        Raises:
            ValueError: An action is for a component that is not in the
                header, or a record is invalid.
        """
        mask = 0
        for number in header.components:
            mask |= 1 << number
        for action in actions:
            if action.components is not None and action.components & ~mask:
                raise ValueError(
                    f'the action for the components 0x{action.components:02x}'
                    f' has components that are not in the header '
                    f'{header.components}')
        data = header.to_data() + b''.join(a.to_data() for a in actions)
        return cls.from_data(data + hashlib.md5(data).digest())

    def to_data(self) -> bytes:
        """Encode the image with its MD5 checksum."""
        data = self.header.to_data() + b''.join(
            a.to_data() for a in self.actions)
        return data + hashlib.md5(data).digest()

    def write(self, filename: str) -> None:
        """Write the image to a file.

        Raises:
            OSError: The file cannot be written.
        """
        data = self.to_data()
        with open(filename, 'wb') as file:
            file.write(data)

    def _from_file(self, filename: str) -> None:
        with open(filename, "rb") as file:
            file_data = file.read()
        self._from_data(file_data)

    def _from_data(self, file_data: bytes) -> None:
        file_size = len(file_data)

        ################################
        # Upgrade Image Header
        self.header = UpgradeImageHeaderRecord(file_data)
        off = self.header.length

        ################################
        # verify image checksum
        self._check_md5_sum(file_data)

        ################################
        # Upgrade Actions
        while (off + HPM_IMAGE_CHECKSUM_SIZE) < len(file_data):
            action = UpgradeActionRecord.create_from_data(file_data[off:])
            self.actions.append(action)
            off += action.length

        ################################
        # Image checksum
        self.checksum = ImageChecksumRecord(file_data[off:file_size])
