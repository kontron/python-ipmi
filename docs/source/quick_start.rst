Quick start
===========

Importing the library
---------------------

After you successfully installed the **python-ipmi** library, import it in your python environment:

.. code:: python
  
  import pyipmi
  import pyipmi.interfaces

Creating the session
--------------------

Authenticated :abbr:`IPMI (Intelligent Platform Management Interface)` communication to the :abbr:`BMC (Board Management Controller)` is accomplished by establishing a session. Once established, a session is identified by a Session ID. The Session ID identifies a connection between a given remote user and :abbr:`BMC (Board Management Controller)`, using either the :abbr:`LAN (Local Area Network)` or Serial/Modem connection.

Before establishing the session the interface type shall be defined. These are the most common interface types included in this library:

  * **'rmcpplus'** - native :abbr:`RMCP (Remote Management Control Protocol)`\+ (IPMI v2.0 over :abbr:`LAN (Local Area Network)`, like ``ipmitool -I lanplus``). Encrypted sessions need the `cryptography`_ package (``pip install python-ipmi[rmcpplus]``).
  * **'rmcp'** - using native :abbr:`RMCP (Remote Management Control Protocol)` encapsulation over :abbr:`LAN (Local Area Network)` (so called :abbr:`IPMI (Intelligent Platform Management Interface)` over :abbr:`LAN (Local Area Network)`). This interface requires only common python libraries.
  * **'ipmitool'** - so called legacy :abbr:`RMCP (Remote Management Control Protocol)`, still an :abbr:`IPMI (Intelligent Platform Management Interface)` over :abbr:`LAN (Local Area Network)`, but requires IPMITOOL as backend. This interface requires `ipmitool`_  compiled and installed, and each time an ipmitool command is issued a new session is established with the Target (left for legacy purposes; used before native rmcp was not implemented yet).
  * **'aardvark'** - :abbr:`IPMB (Intelligent Platform Management Bus)` interface (using the `Total Phase`_ Aardvark)
  * **'mock'** - This interface uses the ipmitool raw command to "emulate" an :abbr:`RMCP (Remote Management Control Protocol)` session. It uses the session information to assemble the correct ipmitool parameters. Therefore, a session must be established before any request can be sent.

Then you create an instance of the ``pyipmi.Ipmi`` object using the ``interface`` instance just created, and set also the required parameters of the interface type. You should also set the :abbr:`IPMI (Intelligent Platform Management Interface)` **Target**. For the :abbr:`BMC (Board Management Controller)` of a server this is ``pyipmi.Target(0x20)`` without a routing. A routing is only needed for targets that are reachable through a bridge, e.g. blades and AMCs in ATCA or MicroTCA systems (see `Bridged targets`_). Finally, you can try to establish a session. If there is a connection problem (no response), then you get the following error during session establishment: 

.. error::

  timeout: timed out 

This runtime error occurs anytime with any method in case of no response.

Native RMCP interface
*********************

Here is an example to create a native :abbr:`RMCP (Remote Management Control Protocol)` interface:

.. code:: python 

  interface = pyipmi.interfaces.create_interface(interface='rmcp',
                                               slave_address=0x81,
                                               host_target_address=0x20,
                                               keep_alive_interval=1)
  ipmi = pyipmi.create_connection(interface)
  ipmi.session.set_session_type_rmcp(host='10.0.114.199', port=623)
  ipmi.session.set_auth_type_user(username='admin', password='admin')
  
  ipmi.target = pyipmi.Target(ipmb_address=0x20)

  ipmi.session.establish()
  device_id = ipmi.get_device_id()

  # Below code used only to print out the device ID information
  print('''
  Device ID:          %(device_id)s
  Device Revision:    %(revision)s
  Firmware Revision:  %(fw_revision)s
  IPMI Version:       %(ipmi_version)s
  Manufacturer ID:    %(manufacturer_id)d (0x%(manufacturer_id)04x)
  Product ID:         %(product_id)d (0x%(product_id)04x)
  Device Available:   %(available)d
  Provides SDRs:      %(provides_sdrs)d
  Additional Device Support:
  '''[1:-1] % device_id.__dict__)
  functions = (
          ('SENSOR', 'Sensor Device'),
          ('SDR_REPOSITORY', 'SDR Repository Device'),
          ('SEL', 'SEL Device'),
          ('FRU_INVENTORY', 'FRU Inventory Device'),
          ('IPMB_EVENT_RECEIVER', 'IPMB Event Receiver'),
          ('IPMB_EVENT_GENERATOR', 'IPMB Event Generator'),
          ('BRIDGE', 'Bridge'),
          ('CHASSIS', 'Chassis Device')
  )
  for n, s in functions:
      if device_id.supports_function(n):
          print('  %s' % s)
  if device_id.aux is not None:
      print('Aux Firmware Rev Info:  [%s]' % (
              ' '.join('0x%02x' % d for d in device_id.aux)))

For ``create_interface`` method the first argument tells that a native RMCP interface shall be created, while for the rest of the arguments the default values are shown. After creating an instance of the ``interface`` object the interface parameters shall be set with ``set_session_type_rmcp`` and ``set_auth_type_user`` methods of the session as shown above. If authentication fails during session establishment an error of the following form shall be expected:

.. error::

  CompletionCodeError: CompletionCodeError cc=0x81 desc=Unknown error description


Native RMCP+ interface
**********************

The ``rmcpplus`` interface establishes an IPMI v2.0 session. Without ``cipher_suite`` the cipher suites 17 and 3 are tried:

.. code:: python

  interface = pyipmi.interfaces.create_interface('rmcpplus', cipher_suite=3)
  ipmi = pyipmi.create_connection(interface)
  ipmi.session.set_session_type_rmcp(host='10.0.0.1', port=623)
  ipmi.session.set_auth_type_user(username='admin', password='admin')
  ipmi.session.set_priv_level('ADMINISTRATOR')

  ipmi.target = pyipmi.Target(ipmb_address=0x20)

  ipmi.open()
  device_id = ipmi.get_device_id()
  ipmi.close()

ipmitool command:

.. code:: shell

    ipmitool -I lanplus -C 3 -H 10.0.0.1 -p 623 -U "admin" -P "admin" -L ADMINISTRATOR raw 0x06 0x01

Device quirks
*************

Some devices do not answer exactly as the IPMI specification expects. The native ``rmcp`` and ``rmcpplus`` interfaces can be configured to accept these answers with the ``quirks_cfg`` argument:

.. code:: python

  interface = pyipmi.interfaces.create_interface(
      'rmcp', quirks_cfg={'rmcp_ignore_rq_seq': True})

The supported quirks are:

* ``rmcp_ignore_rq_seq`` - do not check the sequence number of a response against the request. Use this if requests time out although the device answers; the debug log then shows ``discarding message that does not match the request``. Some shelf managers and carrier managers (e.g. VadaTech) replace the sequence number of bridged requests in their responses.
* ``rmcp_ignore_sdu_length`` - do not check the payload length of received IPMI v1.5 messages against the length field of the message header. Use this for devices that send a wrong length. With ``rmcpplus`` this only affects the messages before the session is established.

Run with debug logging (``logging.basicConfig(level=logging.DEBUG)``) to see why a response was rejected, e.g. ``sequence number mismatch``.

Legacy RMCP interface with IPMITOOL as backend
**********************************************

An example showing how to setup the interface and the connection using the ipmitool as backend with network interface:

.. code:: python

  interface = pyipmi.interfaces.create_interface(interface='ipmitool', 
                                                 interface_type='lan')
  ipmi = pyipmi.create_connection(interface)
  ipmi.session.set_session_type_rmcp('10.0.0.1', port=623)
  ipmi.session.set_auth_type_user('admin', 'admin')

  ipmi.target = pyipmi.Target(ipmb_address=0x20)

  ipmi.session.establish()
  ipmi.get_device_id()

where in the ``create_interface`` method the supported interface types for ipmitool are **'lan'** , **'lanplus'**, and **'serial-terminal'**.

ipmitool command:

.. code:: shell

    ipmitool -I lan -H 10.0.0.1 -p 623 -U "admin" -P "admin" raw 0x06 0x01

Bridged targets
***************

In :abbr:`ATCA (Advanced Telecommunication Computing Architecture)` and :abbr:`uTCA (Micro Telecommunication Computing Architecture)` systems the controllers of blades and AMCs are not reachable directly, but only through the shelf manager or :abbr:`MCH (MicroTCA Carrier Hub)` that forwards (bridges) the requests on :abbr:`IPMB (Intelligent Platform Management Bus)`. For these targets the ``ipmb_address`` argument of the **Target** is the :abbr:`IPMI (Intelligent Platform Management Interface)` address of the target, and the ``routing`` argument is the path over which the target is reachable. The path is given as a list of tuples in the form (requester address, responder address, bridge channel), one per hop.

.. warning::

  Do not set a routing to talk to the :abbr:`BMC (Board Management Controller)` of a server itself. The bridged request is sent to a target that does not exist and fails, e.g. with completion code ``0x83`` (NAK on write) or ``ipmitool failed``.

Example for an :abbr:`ATCA (Advanced Telecommunication Computing Architecture)` blade with the IPMB address 0x82 behind the shelf manager:

.. code:: python

  ipmi.target = pyipmi.Target(ipmb_address=0x82,
                              routing=[(0x81, 0x20, 0), (0x20, 0x82, None)])

Here are three examples to have a better understanding about the format of the routing:

* **Example #1**: access to an :abbr:`ATCA (Advanced Telecommunication Computing Architecture)` blade in a chassis

  - slave = 0x81, target = 0x82
  - routing = [(0x81,0x20,0),(0x20,0x82,None)]


.. graphviz::

    digraph g{
      rankdir=LR;
    
      nd1 [label="0x81"]
      nd2 [label="0x20"]
      nd3 [label="0x82"]
      nd4 [label="0x20"]
     
      nd1 -> nd2 [label="channel=0"]
      nd2 -> nd3 -> nd4
      
      subgraph cluster0 {
        label="Slave"
        nd1;
      }
      subgraph cluster3 {
        label="Chassis"
        subgraph cluster1 {
          label="ATCA Blade (Target)"
          nd3;
          nd4;
        }
        nd2;
      }
    }


* **Example #2**: access to an :abbr:`MMC (Module Management Controller)` of an :abbr:`AMC (Advanced Mezzanine Card)` plugged into a :abbr:`CM (Carrier Module)` in a :abbr:`uTCA (Micro Telecommunication Computing Architecture)`-:abbr:`MCH (MicroTCA Carrier Hub)` chassis with :abbr:`ShMC (Shelf Management Controller)`

  - slave = 0x81, target = 0x72
  - routing = [(0x81,0x20,0),(0x20,0x82,7),(0x20,0x72,None)]

.. graphviz::

    digraph g{
      rankdir=LR;
    
      nd1 [label="0x81"]
      nd2 [label="0x20"]
      nd3 [label="0x82"]
      nd4 [label="0x20"]
      nd5 [label="0x72"]
    
      nd1 -> nd2 [label="channel=0"]
      nd2 -> nd3 -> nd4
      nd4 -> nd5 [label="channel=7"]
      
      subgraph cluster0 {
        label="Slave"
        nd1;
      }
      subgraph cluster3 {
        label="uTCA - MCH"
        subgraph cluster1 {
          label="CM"
          nd3;
          nd4;
        }
        subgraph cluster2 {
          label="ShMC"
          nd2;
        }
      }
      subgraph cluster5 {
        label="AMC (Target)"
        subgraph cluster4 {
          label="MMC"
          nd5;
        }
      }
    }


* **Example #3**: access to an :abbr:`MMC (Module Management Controller)` of an :abbr:`AMC (Advanced Mezzanine Card)` plugged into :abbr:`ATCA (Advanced Telecommunication Computing Architecture)` :abbr:`AMC (Advanced Mezzanine Card)` carrier

  - slave = 0x81, target = 0x80
  - routing = [(0x81,0x20,0),(0x20,0x8e,7),(0x20,0x80,None)]

.. graphviz::

    digraph g{
      rankdir=LR;
    
      nd1 [label="0x81"]
      nd2 [label="0x20"]
      nd3 [label="0x8E"]
      nd4 [label="0x20"]
      nd5 [label="0x80"]
    
      nd1 -> nd2 [label="channel=0"]
      nd2 -> nd3 -> nd4
      nd4 -> nd5 [label="channel=7"]
     
      subgraph cluster0 {
        label="Slave"
        nd1;
      }
      subgraph cluster3 {
        label="ATCA"
        subgraph cluster1 {
          label="AMC Carrier"
          nd3;
          nd4;
        }
        nd2;
      }
      subgraph cluster5 {
        label="AMC (Target)"
        subgraph cluster4 {
          label="MMC"
          nd5;
        }
      }
    }


ipmitool command for example #1:

.. code:: shell

    ipmitool -I lan -H 10.0.0.1 -p 623 -U "admin" -P "admin" -t 0x82 -b 0 -l 0 raw 0x06 0x01

Serial interface with IPMITOOL as backend
*****************************************

An example that shows how to setup the interface and the connection using the ipmitool as backend with serial interfaces:

.. code:: python

  interface = pyipmi.interfaces.create_interface(interface='ipmitool', 
                                                 interface_type='serial-terminal')
  ipmi = pyipmi.create_connection(interface)
  ipmi.session.set_session_type_serial('/dev/tty2', 115200)

  ipmi.target = pyipmi.Target(0xb2)

  ipmi.session.establish()
  ipmi.get_device_id()

ipmitool command:

.. code:: shell

    ipmitool -I serial-terminal -D /dev/tty2:115200 -t 0xb2 -l 0 raw 0x06 0x01

System interface with the Linux IPMI driver
*******************************************

The ``ipmidev`` interface uses the Linux IPMI driver (``ipmi_devintf`` with e.g. ``ipmi_si`` for KCS, SMIC and BT or ``ipmi_ssif``) to access the system interface of the BMC via ``/dev/ipmi0``. No session is needed.

.. code:: python

  interface = pyipmi.interfaces.create_interface('ipmidev', port='/dev/ipmi0')
  ipmi = pyipmi.create_connection(interface)
  ipmi.target = pyipmi.Target(0x20)
  ipmi.open()
  ipmi.get_device_id()

Requests to the BMC (no target address or ``0x20``) are sent to the system interface. Requests to other targets are bridged by the BMC: either to the target IPMB address on channel 0 or, with a routing of one bridge, on the given channel, e.g. ``pyipmi.Target(0x72, routing=[(0x20, 0x20, 7), (0x20, 0x72, None)])``. Bridging over more than one hop is not supported.

ipmitool command:

.. code:: shell

    pyipmi -I ipmidev bmc info

System interface of another host over SSH
*****************************************

The ``ipmidevssh`` interface sends the requests through the Linux IPMI driver of another host, e.g. the payload of a board tested from a lab machine. It logs in to the host over SSH and starts a small relay there with the host's ``python3``; nothing else has to be installed on the host. This side needs paramiko (``pip install python-ipmi[ipmidevssh]``). The targets are addressed as with ``ipmidev``.

.. code:: python

  interface = pyipmi.interfaces.create_interface('ipmidevssh',
                                                 host='10.0.0.1',
                                                 user='root',
                                                 password='secret')
  ipmi = pyipmi.create_connection(interface)
  ipmi.target = pyipmi.Target(0x20)
  ipmi.open()
  ipmi.get_device_id()

Without ``password`` and ``key_file`` the keys of the SSH agent and ``~/.ssh`` are tried. The host key is not checked. If the host is reset, the SSH session ends; open the connection again once the host is up.

IPMB with openipmblink
**********************

For :abbr:`IPMB (Intelligent Platform Management Bus)` interface with the openipmblink bridge, pass the bridge's data serial port and the IPMB bus number (0 or 1). The own IPMB address of that bus is set to ``slave_address`` when the interface is opened.

.. code:: python

  interface = pyipmi.interfaces.create_interface('openipmblink',
                                               slave_address=0x20,
                                               port='/dev/ttyACM1',
                                               bus=0)
  ipmi = pyipmi.create_connection(interface)
  ipmi.target = pyipmi.Target(ipmb_address=0xb4)
  ipmi.open()
  device_id = ipmi.get_device_id()

Both buses of the bridge can be used at the same time; the interfaces share the serial port.

The interface also answers requests addressed to its own IPMB address. This works the same way for all IPMB interfaces (``openipmblink``, ``aardvark`` and ``ipmbdev``), each takes a ``router`` argument. Incoming messages are passed to a ``MessageRouter``: responses are matched to the pending requests, requests are passed to the handler registered for their NetFn and command. Requests without a handler get completion code ``0xC1`` (invalid command). Without a router, incoming requests are ignored.

.. code:: python

  from pyipmi.interfaces.router import MessageRouter
  from pyipmi.msgs import bmc, constants

  def get_device_id(req):
      rsp = bmc.GetDeviceIdRsp()
      rsp.completion_code = constants.CC_OK
      rsp.device_id = 0x12
      return rsp

  router = MessageRouter()
  router.register_handler(constants.NETFN_APP, constants.CMDID_GET_DEVICE_ID,
                          get_device_id)
  interface = pyipmi.interfaces.create_interface('openipmblink',
                                               slave_address=0x20,
                                               port='/dev/ttyACM1',
                                               bus=0,
                                               router=router)
  interface.open()

Handlers run in a worker thread of the router. ``register_raw_handler()`` registers a handler that gets the interface, the IPMB header and the raw request data and returns the raw response data. See ``examples/interface_openipmblink.py`` for the bridge self-test.

The ``port`` can also be a pyserial URL, e.g. ``socket://localhost:5555`` for a bridge shared over TCP. ``examples/bmc_openipmblink.py`` runs a BMC on bus 1 and shares the bridge this way, so ``pyipmi`` can send requests from bus 0:

.. code:: shell

  pyipmi -I openipmblink -o port=socket://localhost:5555,bus=0,address=0x24 -t 0x20 bmc info

IPMB with the KCM
*****************

The KCM is connected to both :abbr:`IPMB (Intelligent Platform Management Bus)` buses of a chassis, IPMB-A on channel 0 and IPMB-B on channel 1. Pass the serial port of the KCM and the channel. When the interface is opened, the own IPMB address of the channel is set to ``slave_address`` and its I2C bit rate to ``i2c_speed``. A channel of the KCM that no interface uses is disabled then: the KCM keeps the configuration of its channels, and a channel configured earlier, e.g. channel 1 after a session with both channels, would otherwise go on acknowledging messages that nobody receives.

.. code:: python

  interface = pyipmi.interfaces.create_interface('kcm',
                                               slave_address=0x20,
                                               port='/dev/ttyUSB0',
                                               channel=1)
  ipmi = pyipmi.create_connection(interface)
  ipmi.target = pyipmi.Target(ipmb_address=0x82)
  ipmi.open()
  device_id = ipmi.get_device_id()

Both channels can be used at the same time; the interfaces share the serial port. Incoming requests, e.g. the Platform Event Messages of the IPMCs, are handled with a ``router`` like on the other IPMB interfaces.

.. code:: shell

  pyipmi -I kcm -o port=/dev/ttyUSB0,channel=1 -t 0x82 bmc info

VITA 46.11 systems have redundant IPMBs, and a compliant IPMC alternates its messages between IPMB-A and IPMB-B. With ``channel='ab'`` the interface uses both channels the same way: it sends the messages alternately on IPMB-A and IPMB-B, sends a message on the other IPMB if the KCM fails to send it, and accepts the responses on both IPMBs.

.. code:: shell

  pyipmi -I kcm -o port=/dev/ttyUSB0,channel=ab -t 0x82 bmc info

To test this behaviour of an IPMC, a channel can be disabled, e.g. to simulate a failed IPMB-B: nothing is sent on it any more, and its own address is set to ``DISABLED_SLAVE_ADDRESS`` (FEh), so the KCM acknowledges none of the IPMC's messages on it and the IPMC has to send them on the other IPMB. The channel of each received message is recorded:

.. code:: python

  interface.disable_channel(1)
  interface.clear_received_channels()
  ipmi.get_device_id()
  assert interface.received_channels() == [0]
  interface.enable_channel(1)

The I2C bit rate of a channel can be changed while the interface is open, e.g. to 400 kHz, the FAST-MODE of VITA 46.11, on IPMB-B: ``interface.set_i2c_speed(400000, channel=1)``. Without a channel it is changed on all channels of the interface.

IPMB with Aardvark
******************

For :abbr:`IPMB (Intelligent Platform Management Bus)` interface with Aardvark tool you should use the following code:

.. code:: python

  interface = pyipmi.interfaces.create_interface('aardvark',
                                               slave_address=0x20,
                                               serial_number='2237-523145')
  ipmi = pyipmi.create_connection(interface)
  ipmi.target = pyipmi.Target(ipmb_address=0xb4)
  device_id = ipmi.get_device_id()

  # Below code used only to print out the device ID information
  print('''
  Device ID:          %(device_id)s
  Device Revision:    %(revision)s
  Firmware Revision:  %(fw_revision)s
  IPMI Version:       %(ipmi_version)s
  Manufacturer ID:    %(manufacturer_id)d (0x%(manufacturer_id)04x)
  Product ID:         %(product_id)d (0x%(product_id)04x)
  Device Available:   %(available)d
  Provides SDRs:      %(provides_sdrs)d
  Additional Device Support:
  '''[1:-1] % device_id.__dict__)

  functions = (
          ('SENSOR', 'Sensor Device'),
          ('SDR_REPOSITORY', 'SDR Repository Device'),
          ('SEL', 'SEL Device'),
          ('FRU_INVENTORY', 'FRU Inventory Device'),
          ('IPMB_EVENT_RECEIVER', 'IPMB Event Receiver'),
          ('IPMB_EVENT_GENERATOR', 'IPMB Event Generator'),
          ('BRIDGE', 'Bridge'),
          ('CHASSIS', 'Chassis Device')
  )
  for n, s in functions:
      if device_id.supports_function(n):
          print('  %s' % s)

  if device_id.aux is not None:
      print('Aux Firmware Rev Info:  [%s]' % (
              ' '.join('0x%02x' % d for d in device_id.aux)))

Sending IPMI commands
---------------------

You can send an :abbr:`IPMI (Intelligent Platform Management Interface)` message using the predefined command name

+------------------------------------------------------------+
| **send_message_by_name(name, *args, **kwargs)**            |
+------------------------------------------------------------+

where the ``name`` argument represents the string name of the command as listed in the last column of table from `commands`_. For commands which do not require data to be sent name is the only argument to be passed.
The returned value is on object which types depend on the name of the issued command.

The following example requests the device ID:

.. code:: python

  ipmi.send_message_by_name('GetDeviceId')

.. note::

  The returned object in this case is different from the one shown for the native :abbr:`RMCP (Remote Management Control Protocol)` example shown above.

The fields of a request or response message are returned by
``field_values()``, by name and in the order of the message, and as text
by ``format_fields()``, e.g. to print a response:

.. code:: python

  rsp = ipmi.send_message_by_name('GetDeviceId')
  for (name, value) in rsp.format_fields():
      print(f'{name}: {value}')

The raw value comes first, then the decoded one: a number in hex and in
decimal (``0x3a98 (15000)``), a bitfield as its raw value and its bits
(``[0x89] device_revision=9, provides_device_sdrs=1``), and byte data as hex
bytes.

Reading sensors
---------------

:meth:`~pyipmi.sensor.Sensor.find_sensors` searches the sensor records by
name and sensor type. The name is a glob pattern that ignores case, the
type a ``SENSOR_TYPE_*`` constant or a name like ``'temperature'``,
``'voltage'`` or ``'fan'``. :meth:`~pyipmi.sensor.Sensor.read_sensor`
reads a sensor and converts the raw reading to the sensor unit:

.. code:: python

  for record in ipmi.find_sensors(name='CPU*', sensor_type='temperature'):
      reading = ipmi.read_sensor(record)
      print(reading.name, reading.value, reading.unit,
            reading.state_names())

Reading the records is slow, keep them to read the sensors repeatedly. The
command line tool does the same with ``pyipmi sensor find`` and
``pyipmi sensor read``, e.g. ``pyipmi sensor read 'CPU*' -t temperature``.

Closing the session
-------------------

When you finish, close your session with ``session_close`` method.

.. code:: python

  ipmi.session.close()

As a beginner, you might find useful the debugging capabilities of this library. You can use the logging of the **python-ipmi** library by setting the following lines:

.. code:: python

  import logging
  logging.basicConfig(filename='ipmi_debug.log', filemode='w', level=logging.DEBUG)

in which case debug, info and warning messages are all recorded in the **'ipmi_debug.log'** file.

.. note::

  It is assumed in all code examples that the instantiation of the ``pyipmi.Ipmi`` object is called **ipmi**, thus **ipmi** will proceed all the methods and attributes of the ``pyipmi.Ipmi`` object.

.. _Total Phase: http://www.totalphase.com
.. _ipmitool: https://codeberg.org/IPMITool/ipmitool
.. _commands: https://github.com/kontron/python-ipmi/blob/master/docs/commands.rst
.. _cryptography: https://pypi.org/project/cryptography/
