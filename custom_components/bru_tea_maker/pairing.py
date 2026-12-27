"""Pairing with the BRU tea maker.

BRU only talks over a bond made by LE Secure Connections Numeric Comparison:
both sides show a 6-digit code and each has to confirm it. BRU's side is
confirmed on its own screen. On a local adapter, BlueZ asks its pairing agent
to confirm the other side, so one is registered while a pairing runs;
anything else (such as an ESPHome Bluetooth proxy) answers on its own and
never reaches the agent.

A pairing BRU rejects can still look successful from this side: a proxy that
cannot confirm a code pairs without one, and BRU then hangs up and drops the
bond. So a pairing only counts once BRU answers on a new connection.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any

from bleak.backends import BleakBackend
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)
from dbus_fast import BusType, DBusError, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import DBusObjectPath, DBusStr, DBusUInt32
from dbus_fast.service import ServiceInterface, method

from .const import COMMAND_UUID, LOGGER, STATUS_UUID
from .protocol import OP_STATUS, build_frame, is_valid_frame

_AGENT_PATH = "/homeassistant/bru_tea_maker/agent"
_REJECTED = "org.bluez.Error.Rejected"

# BRU itself gives up 30 s after the pairing request; this only catches a
# pairing that ends without an answer.
_PAIR_TIMEOUT = 45
# Resuming the bond, subscribing and one status reply. Resuming takes well
# under a second; a proxy gives up on encryption after 8 s.
_CHECK_TIMEOUT = 30
_UNPAIR_TIMEOUT = 10
# After BlueZ forgets the bond it also forgets the device, and Home Assistant
# has no adapter for it until its next advertisement (about 1 s apart in
# pairing mode). Until then every connection attempt fails at once.
_REAPPEAR_TIMEOUT = 15
_REAPPEAR_DELAY = 1

# One pairing at a time: BlueZ has one default agent.
_pairing_lock = asyncio.Lock()


class BruPairingError(Exception):
    """Pairing failed. ``reason`` names the failure for the config flow."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _forget_bluez_bonds(bus: MessageBus, address: str) -> bool:
    """Make every local adapter forget its bond with the tea maker.

    Done over D-Bus without connecting: in pairing mode BRU starts pairing
    as soon as something connects, and removing the device on that
    connection cancels the pairing and makes BRU show "pairing failed".
    Returns whether a bond was forgotten.
    """
    forgotten = False
    try:
        manager = await _interface(bus, "/", "org.freedesktop.DBus.ObjectManager")
        objects = await manager.call_get_managed_objects()
        for path, interfaces in objects.items():
            device = interfaces.get("org.bluez.Device1")
            if (
                device is None
                or str(device["Address"].value).upper() != address
                or not device["Paired"].value
            ):
                continue
            adapter_path = path.rsplit("/", 1)[0]
            adapter = await _interface(bus, adapter_path, "org.bluez.Adapter1")
            await adapter.call_remove_device(path)
            LOGGER.debug("Forgot the bond on %s", adapter_path)
            forgotten = True
    except DBusError as err:
        LOGGER.debug("Could not forget the BlueZ bonds: %r", err)
    return forgotten


async def _forget_bond(client: BleakClientWithServiceCache) -> bool:
    """Make the proxy forget its bond with the tea maker.

    A bond BRU no longer has makes the next pairing fail: the proxy tries
    the old key instead of pairing. A proxy can only forget it while
    connected. Returns whether a bond was forgotten.
    """
    try:
        async with asyncio.timeout(_UNPAIR_TIMEOUT):
            await client.unpair()
    except (BleakError, NotImplementedError, TimeoutError) as err:
        LOGGER.debug("No old bond forgotten: %r", err)
        return False
    return True


async def _drop(client: BleakClientWithServiceCache) -> None:
    """Disconnect, ignoring a link that is already gone."""
    with suppress(BleakError, TimeoutError):
        await client.disconnect()


class BruPairing:
    """One pairing attempt, driven by the config flow.

    ``passkey`` resolves with the code when a local adapter asks for it to be
    confirmed; the pairing then waits for ``confirm()``.
    """

    def __init__(
        self,
        ble_device: BLEDevice,
        ble_device_callback: Callable[[], BLEDevice] | None = None,
    ) -> None:
        self.address = ble_device.address.upper()
        self._ble_device = ble_device
        self._ble_device_callback = ble_device_callback or (lambda: ble_device)
        loop = asyncio.get_running_loop()
        self.passkey: asyncio.Future[int] = loop.create_future()
        self._confirmed: asyncio.Future[bool] = loop.create_future()

    def confirm(self) -> None:
        """Accept the code on Home Assistant's side."""
        if not self._confirmed.done():
            self._confirmed.set_result(True)

    def cancel(self) -> None:
        """Give up on the code, for example when BlueZ cancels the request."""
        if not self._confirmed.done():
            self._confirmed.set_result(False)

    async def async_wait_confirmed(self) -> bool:
        """Return whether the code was accepted before the attempt ended."""
        return await self._confirmed

    async def async_run(self) -> None:
        """Pair, then check the pairing. Raises BruPairingError on failure."""
        try:
            async with _pairing_lock:
                async with _pairing_agent(self) as bus:
                    await self._pair(bus)
                # Without the agent, a bond BRU did not keep fails here
                # instead of asking for a code again.
                await self._check()
        finally:
            self.cancel()

    async def _connect(self) -> BleakClientWithServiceCache:
        try:
            return await establish_connection(
                BleakClientWithServiceCache,
                self._ble_device,
                self._ble_device.name or self._ble_device.address,
                max_attempts=3,
                use_services_cache=False,
                ble_device_callback=self._ble_device_callback,
            )
        except BleakOutOfConnectionSlotsError as err:
            raise BruPairingError("no_connection_slots") from err
        except (BleakError, TimeoutError) as err:
            raise BruPairingError("cannot_connect") from err

    async def _reconnect(self) -> BleakClientWithServiceCache:
        """Connect again after forgetting the bond, once BRU is seen again."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _REAPPEAR_TIMEOUT
        while True:
            try:
                return await self._connect()
            except BruPairingError:
                if loop.time() >= deadline:
                    raise
            await asyncio.sleep(_REAPPEAR_DELAY)

    async def _pair(self, bus: MessageBus | None) -> None:
        """Pair from scratch, then disconnect without a request.

        A request right after a new pairing makes BRU restart and lose the
        bond, so nothing is sent on this connection.
        """
        # Removing the device makes Home Assistant wait for BRU to be seen
        # again before it can connect.
        if bus is not None and await _forget_bluez_bonds(bus, self.address):
            client = await self._reconnect()
        else:
            client = await self._connect()
        try:
            if client.backend_id != BleakBackend.BLUEZ_DBUS and await _forget_bond(
                client
            ):
                # Forgetting the bond also ends the link, through a proxy
                # moments later while is_connected still says True.
                await _drop(client)
                client = await self._reconnect()
            async with asyncio.timeout(_PAIR_TIMEOUT):
                await client.pair()
        except TimeoutError as err:
            raise BruPairingError("pair_timeout") from err
        except BleakError as err:
            # After failed attempts BRU refuses new ones for a while without
            # showing a code. A proxy never hands over the code, so there the
            # two cannot be told apart.
            refused = (
                client.backend_id == BleakBackend.BLUEZ_DBUS and not self.passkey.done()
            )
            raise BruPairingError(
                "pair_refused" if refused else "pair_rejected"
            ) from err
        finally:
            await _drop(client)

    async def _check(self) -> None:
        """Check on a new connection that BRU kept the bond and answers."""
        reply: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()

        def on_notify(_sender: object, data: bytearray) -> None:
            frame = bytes(data)
            if is_valid_frame(frame) and frame[2] == OP_STATUS + 1 and not reply.done():
                reply.set_result(frame)

        try:
            client = await self._connect()
        except BruPairingError as err:
            raise BruPairingError("pair_not_kept") from err
        try:
            async with asyncio.timeout(_CHECK_TIMEOUT):
                await client.pair()
                await client.start_notify(STATUS_UUID, on_notify)
                await client.write_gatt_char(
                    COMMAND_UUID, build_frame(OP_STATUS), response=False
                )
                await reply
        except (BleakError, TimeoutError) as err:
            raise BruPairingError("pair_not_kept") from err
        finally:
            await _drop(client)


class _PairingAgent(ServiceInterface):
    """org.bluez.Agent1 that only answers for the tea maker being paired.

    While it is registered it is the adapter's default agent, so it is also
    asked about other devices pairing with the host; those are rejected.
    """

    def __init__(self, pairing: BruPairing) -> None:
        super().__init__("org.bluez.Agent1")
        self._pairing = pairing

    def _check_device(self, device: str) -> None:
        """Reject a request about any other device."""
        # /org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF -> AA:BB:CC:DD:EE:FF
        address = device.rsplit("/dev_", 1)[-1].replace("_", ":").upper()
        if address != self._pairing.address:
            raise DBusError(_REJECTED, "Not the tea maker being paired")

    @method()
    async def RequestConfirmation(  # noqa: N802
        self, device: DBusObjectPath, passkey: DBusUInt32
    ) -> None:
        self._check_device(device)
        if self._pairing.passkey.done():
            raise DBusError(_REJECTED, "Code already handed over")
        LOGGER.debug("BlueZ asks to confirm the code for %s", device)
        self._pairing.passkey.set_result(passkey)
        if not await self._pairing.async_wait_confirmed():
            LOGGER.debug("The code for %s was not confirmed", device)
            raise DBusError(_REJECTED, "Code not confirmed")
        LOGGER.debug("The code for %s was confirmed", device)

    @method()
    def RequestAuthorization(self, device: DBusObjectPath) -> None:  # noqa: N802
        self._check_device(device)

    @method()
    def AuthorizeService(  # noqa: N802
        self, device: DBusObjectPath, uuid: DBusStr
    ) -> None:
        self._check_device(device)

    @method()
    def Cancel(self) -> None:  # noqa: N802
        LOGGER.debug("BlueZ cancelled the pairing request")
        self._pairing.cancel()

    @method()
    def Release(self) -> None:  # noqa: N802
        pass


async def _interface(bus: MessageBus, path: str, name: str) -> Any:
    node = await bus.introspect("org.bluez", path)
    return bus.get_proxy_object("org.bluez", path, node).get_interface(name)


async def _set_pairable(bus: MessageBus, adapter: str, pairable: bool) -> None:
    properties = await _interface(bus, adapter, "org.freedesktop.DBus.Properties")
    await properties.call_set("org.bluez.Adapter1", "Pairable", Variant("b", pairable))
    LOGGER.debug("Set %s Pairable to %s", adapter, pairable)


@asynccontextmanager
async def _pairing_agent(pairing: BruPairing) -> AsyncIterator[MessageBus | None]:
    """Answer BlueZ's pairing requests for ``pairing`` while it runs.

    Yields the system bus, or None on a host without BlueZ.
    """
    # Each adapter that was made pairable, to put back afterwards.
    changed: list[str] = []
    bus: MessageBus | None = None
    try:
        try:
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
            await _register_agent(bus, pairing, changed)
        except Exception as err:  # noqa: BLE001
            LOGGER.debug("No BlueZ pairing agent registered: %r", err)
            if bus is not None:
                await _unregister_agent(bus, changed)
                bus = None
        yield bus
    finally:
        if bus is not None:
            await _unregister_agent(bus, changed)


async def _register_agent(
    bus: MessageBus, pairing: BruPairing, changed: list[str]
) -> None:
    """Make every local adapter pairable and register the agent.

    Home Assistant picks the adapter when it connects, so all of them are
    prepared. Adapters that were not pairable are added to ``changed``.
    """
    manager = await _interface(bus, "/", "org.freedesktop.DBus.ObjectManager")
    objects = await manager.call_get_managed_objects()
    for path, interfaces in objects.items():
        adapter = interfaces.get("org.bluez.Adapter1")
        if adapter is not None and not adapter["Pairable"].value:
            changed.append(path)
            await _set_pairable(bus, path, True)
    bus.export(_AGENT_PATH, _PairingAgent(pairing))
    agents = await _interface(bus, "/org/bluez", "org.bluez.AgentManager1")
    await agents.call_register_agent(_AGENT_PATH, "KeyboardDisplay")
    await agents.call_request_default_agent(_AGENT_PATH)


async def _unregister_agent(bus: MessageBus, changed: list[str]) -> None:
    """Unregister the agent and make the changed adapters unpairable again."""
    try:
        agents = await _interface(bus, "/org/bluez", "org.bluez.AgentManager1")
        with suppress(DBusError):
            await agents.call_unregister_agent(_AGENT_PATH)
        for path in changed:
            await _set_pairable(bus, path, False)
    except Exception as err:  # noqa: BLE001
        LOGGER.debug("Could not fully unregister the pairing agent: %r", err)
    finally:
        bus.disconnect()
