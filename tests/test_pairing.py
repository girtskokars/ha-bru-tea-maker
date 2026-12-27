"""Tests for pairing and the BlueZ pairing agent."""

import asyncio
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from bleak.backends import BleakBackend
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakOutOfConnectionSlotsError
from dbus_fast import DBusError, Variant
import pytest

from custom_components.bru_tea_maker import pairing
from custom_components.bru_tea_maker.pairing import (
    BruPairing,
    BruPairingError,
)

from .conftest import ADDRESS, ble_device

DEVICE_PATH = "/org/bluez/hci0/dev_" + ADDRESS.replace(":", "_")
OTHER_PATH = "/org/bluez/hci0/dev_11_22_33_44_55_66"


STATUS_REPLY = bytearray.fromhex("ff0a45010212345678a1")


@pytest.fixture(autouse=True)
def reset_pairing_state() -> Generator[None]:
    """Check that no test leaves a pairing running."""
    yield
    assert not pairing._pairing_lock.locked()


class FakeBus:
    """The system bus with BlueZ on it, recording the calls made."""

    def __init__(
        self, adapters: dict[str, bool], paired: dict[str, bool] | None = None
    ) -> None:
        self.adapters = dict(adapters)
        # Device paths of the tea maker, and whether each is paired.
        self.paired = dict(paired or {})
        self.removed: list[str] = []
        self.registered: list[str] = []
        self.unregistered: list[str] = []
        self.exported: Any = None
        self.disconnected = False

    async def introspect(self, _service: str, path: str) -> str:
        return path

    def get_proxy_object(self, _service: str, path: str, _node: str) -> Any:
        bus = self
        proxy = MagicMock()

        def get_interface(name: str) -> Any:
            interface = MagicMock()
            if name == "org.freedesktop.DBus.ObjectManager":
                objects: dict[str, Any] = {
                    adapter: {"org.bluez.Adapter1": {"Pairable": Variant("b", value)}}
                    for adapter, value in bus.adapters.items()
                }
                for device, paired in bus.paired.items():
                    objects[device] = {
                        "org.bluez.Device1": {
                            "Address": Variant("s", ble_device().address),
                            "Paired": Variant("b", paired),
                        }
                    }
                interface.call_get_managed_objects = AsyncMock(return_value=objects)
            elif name == "org.bluez.Adapter1":

                async def remove_device(device: str) -> None:
                    bus.removed.append(device)

                interface.call_remove_device = remove_device
            elif name == "org.freedesktop.DBus.Properties":

                async def set_property(_iface: str, _name: str, value: Any) -> None:
                    bus.adapters[path] = value.value

                interface.call_set = set_property
            elif name == "org.bluez.AgentManager1":

                async def register(agent_path: str, _capability: str) -> None:
                    bus.registered.append(agent_path)

                async def unregister(agent_path: str) -> None:
                    bus.unregistered.append(agent_path)

                interface.call_register_agent = register
                interface.call_request_default_agent = AsyncMock()
                interface.call_unregister_agent = unregister
            return interface

        proxy.get_interface = get_interface
        return proxy

    def export(self, _path: str, interface: Any) -> None:
        self.exported = interface

    def disconnect(self) -> None:
        self.disconnected = True


@pytest.fixture
def bus() -> Generator[FakeBus]:
    """Replace the D-Bus system bus."""
    fake = FakeBus({"/org/bluez/hci0": False, "/org/bluez/hci1": True})
    message_bus = MagicMock()
    message_bus.return_value.connect = AsyncMock(return_value=fake)
    with patch.object(pairing, "MessageBus", message_bus):
        yield fake


class FakeClient:
    """The tea maker's connection, reused for every connect of an attempt."""

    def __init__(
        self,
        pair: Any = None,
        *,
        unpair: Any = None,
        reply: bool = True,
        backend_id: str = "esphome",
    ) -> None:
        self.pair = pair or AsyncMock()
        self.disconnect = AsyncMock()
        self.unpair = unpair or AsyncMock()
        # A proxy unless a test says otherwise.
        self.backend_id = backend_id
        self.is_connected = True
        self.reply = reply
        self.written: list[bytes] = []
        self._notify: Any = None

    async def start_notify(self, _uuid: str, callback: Any) -> None:
        self._notify = callback

    async def write_gatt_char(self, _uuid: str, data: bytes, response: bool) -> None:
        self.written.append(bytes(data))
        if self.reply:
            self._notify(None, STATUS_REPLY)


def _connect(*clients: FakeClient | BaseException) -> Any:
    """Answer each connect with the next client or error; the last repeats."""
    queue = list(clients)

    async def connect(*_args: Any, **_kwargs: Any) -> FakeClient:
        client = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(client, BaseException):
            raise client
        client.is_connected = True
        return client

    return patch.object(pairing, "establish_connection", AsyncMock(side_effect=connect))


async def test_agent_held_only_while_pairing(bus: FakeBus) -> None:
    """The agent is registered for the pairing and removed afterwards."""
    client = FakeClient()
    with _connect(client):
        await BruPairing(ble_device()).async_run()
    assert bus.registered == [pairing._AGENT_PATH]
    assert bus.unregistered == [pairing._AGENT_PATH]
    assert bus.disconnected
    # hci0 was made pairable for the pairing and is back to unpairable.
    assert bus.adapters == {"/org/bluez/hci0": False, "/org/bluez/hci1": True}
    # After forgetting the old bond, after pairing and after the check.
    assert client.disconnect.await_count == 3


async def test_agent_removed_after_failure(bus: FakeBus) -> None:
    """A failed pairing also unregisters the agent."""
    with (
        _connect(FakeClient(pair=AsyncMock(side_effect=BleakError("rejected")))),
        pytest.raises(BruPairingError),
    ):
        await BruPairing(ble_device()).async_run()
    assert bus.unregistered == [pairing._AGENT_PATH]
    assert bus.adapters["/org/bluez/hci0"] is False


async def test_agent_removed_after_cancel(bus: FakeBus) -> None:
    """Closing the flow mid-pairing unregisters the agent."""
    started = asyncio.Event()

    async def pair() -> None:
        started.set()
        await asyncio.sleep(3600)

    with _connect(FakeClient(pair=pair)):
        task = asyncio.create_task(BruPairing(ble_device()).async_run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert bus.unregistered == [pairing._AGENT_PATH]


async def test_one_pairing_at_a_time(bus: FakeBus) -> None:
    """A second pairing waits until the first has ended."""
    release = asyncio.Event()

    async def pair() -> None:
        await release.wait()

    first = BruPairing(ble_device())
    second = BruPairing(BLEDevice("11:22:33:44:55:66", "BRU.M2-44556666", {}))
    with _connect(FakeClient(pair=pair)):
        tasks = [asyncio.create_task(p.async_run()) for p in (first, second)]
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(bus.registered) == 1
        release.set()
        await asyncio.gather(*tasks)
    assert bus.registered == [pairing._AGENT_PATH] * 2
    assert bus.unregistered == [pairing._AGENT_PATH] * 2


async def test_no_bluez(caplog: pytest.LogCaptureFixture) -> None:
    """Without BlueZ, pairing still runs (a proxy confirms on its own)."""
    message_bus = MagicMock()
    message_bus.return_value.connect = AsyncMock(side_effect=OSError("no bus"))
    with patch.object(pairing, "MessageBus", message_bus), _connect(FakeClient()):
        await BruPairing(ble_device()).async_run()
    assert "No BlueZ pairing agent registered" in caplog.text


async def test_agent_confirms_only_the_tea_maker(bus: FakeBus) -> None:
    """The agent hands over the code for the tea maker and rejects others."""
    release = asyncio.Event()

    async def pair() -> None:
        await release.wait()

    attempt = BruPairing(ble_device())
    with _connect(FakeClient(pair=pair)):
        task = asyncio.create_task(attempt.async_run())
        for _ in range(5):
            await asyncio.sleep(0)
        agent = bus.exported
        assert agent is not None

        with pytest.raises(DBusError):
            await agent.RequestConfirmation.__wrapped__(agent, OTHER_PATH, 1)
        with pytest.raises(DBusError):
            agent.RequestAuthorization.__wrapped__(agent, OTHER_PATH)
        with pytest.raises(DBusError):
            agent.AuthorizeService.__wrapped__(agent, OTHER_PATH, "uuid")
        agent.RequestAuthorization.__wrapped__(agent, DEVICE_PATH)

        confirmation = asyncio.create_task(
            agent.RequestConfirmation.__wrapped__(agent, DEVICE_PATH, 123456)
        )
        assert await attempt.passkey == 123456
        attempt.confirm()
        await confirmation
        release.set()
        await task


async def test_agent_rejects_unconfirmed_code(bus: FakeBus) -> None:
    """A code that is cancelled is rejected."""
    release = asyncio.Event()

    async def pair() -> None:
        await release.wait()

    attempt = BruPairing(ble_device())
    with _connect(FakeClient(pair=pair)):
        task = asyncio.create_task(attempt.async_run())
        for _ in range(5):
            await asyncio.sleep(0)
        agent = bus.exported
        confirmation = asyncio.create_task(
            agent.RequestConfirmation.__wrapped__(agent, DEVICE_PATH, 42)
        )
        await attempt.passkey
        agent.Cancel.__wrapped__(agent)
        with pytest.raises(DBusError):
            await confirmation
        release.set()
        await task


@pytest.mark.parametrize(
    ("connect", "pair_error", "reason"),
    [
        (BleakOutOfConnectionSlotsError("full"), None, "no_connection_slots"),
        (BleakError("gone"), None, "cannot_connect"),
        (TimeoutError(), None, "cannot_connect"),
        (None, TimeoutError(), "pair_timeout"),
        (None, BleakError("rejected"), "pair_rejected"),
    ],
)
async def test_failure_reasons(
    connect: BaseException | None,
    pair_error: BaseException | None,
    reason: str,
) -> None:
    """Each failure names its reason."""
    client = FakeClient(pair=AsyncMock(side_effect=pair_error))
    with (
        _no_bluez(),
        _connect(connect or client),
        pytest.raises(BruPairingError) as err,
    ):
        await BruPairing(ble_device()).async_run()
    assert err.value.reason == reason


def _no_bluez() -> Any:
    message_bus = MagicMock()
    message_bus.return_value.connect = AsyncMock(side_effect=OSError("no bus"))
    return patch.object(pairing, "MessageBus", message_bus)


async def test_old_bond_forgotten_before_pairing() -> None:
    """Forgetting the bond ends the link, so pairing uses a new connection.

    Through a proxy is_connected still says True for a moment after the
    bond is forgotten.
    """
    calls: list[str] = []
    client = FakeClient(
        unpair=AsyncMock(side_effect=lambda: calls.append("unpair")),
        pair=AsyncMock(side_effect=lambda: calls.append("pair")),
    )
    client.disconnect = AsyncMock(side_effect=lambda: calls.append("disconnect"))
    with _no_bluez(), _connect(client) as connect:
        await BruPairing(ble_device()).async_run()
    # Forget, reconnect, pair, then resume the new bond for the check.
    assert calls == ["unpair", "disconnect", "pair", "disconnect", "pair", "disconnect"]
    assert connect.await_count == 3


async def test_reconnect_waits_for_the_tea_maker() -> None:
    """Until BRU advertises again after BlueZ forgot it, connecting fails."""
    client = FakeClient()
    gone = BleakOutOfConnectionSlotsError("no backend")
    with (
        _no_bluez(),
        _connect(client, gone, gone, client) as connect,
        patch.object(pairing, "_REAPPEAR_DELAY", 0),
    ):
        await BruPairing(ble_device()).async_run()
    assert connect.await_count == 5
    assert client.pair.await_count == 2


async def test_reconnect_gives_up() -> None:
    """A tea maker that does not come back fails the pairing."""
    gone = BleakOutOfConnectionSlotsError("no backend")
    with (
        _no_bluez(),
        _connect(FakeClient(), gone),
        patch.object(pairing, "_REAPPEAR_DELAY", 0),
        patch.object(pairing, "_REAPPEAR_TIMEOUT", 0),
        pytest.raises(BruPairingError) as err,
    ):
        await BruPairing(ble_device()).async_run()
    assert err.value.reason == "no_connection_slots"


@pytest.mark.parametrize(
    "error", [BleakError("no bond"), NotImplementedError(), TimeoutError()]
)
async def test_nothing_to_forget(error: BaseException) -> None:
    """No old bond, or a proxy too old to forget one, still pairs."""
    client = FakeClient(unpair=AsyncMock(side_effect=error))
    with _no_bluez(), _connect(client) as connect:
        await BruPairing(ble_device()).async_run()
    assert client.pair.await_count == 2
    assert connect.await_count == 2


async def test_check_asks_for_the_status() -> None:
    """The check subscribes and asks for the status on a new connection."""
    client = FakeClient()
    with _no_bluez(), _connect(client):
        await BruPairing(ble_device()).async_run()
    assert client.written == [bytes.fromhex("ff044483")]


@pytest.mark.parametrize(
    ("client", "check_connect"),
    [
        (FakeClient(reply=False), None),
        (FakeClient(), BleakError("gone")),
    ],
    ids=["no-reply", "no-reconnect"],
)
async def test_pairing_not_kept(
    client: FakeClient, check_connect: BaseException | None
) -> None:
    """A pairing BRU did not keep fails the check."""
    # One connection to forget the old bond, one to pair.
    clients: list[FakeClient | BaseException] = [client, client]
    if check_connect is not None:
        clients.append(check_connect)
    with (
        _no_bluez(),
        _connect(*clients),
        patch.object(pairing, "_CHECK_TIMEOUT", 0.01),
        pytest.raises(BruPairingError) as err,
    ):
        await BruPairing(ble_device()).async_run()
    assert err.value.reason == "pair_not_kept"


async def test_check_resume_fails() -> None:
    """Resuming a bond BRU dropped fails the check, not the pairing."""
    client = FakeClient(pair=AsyncMock(side_effect=[None, BleakError("error 97")]))
    with _no_bluez(), _connect(client), pytest.raises(BruPairingError) as err:
        await BruPairing(ble_device()).async_run()
    assert err.value.reason == "pair_not_kept"


_DEVICE = "/org/bluez/hci1/dev_F4_14_14_22_E7_3F"


@pytest.mark.parametrize("paired", [True, False], ids=["paired", "not-paired"])
async def test_bluez_bond_forgotten_without_connecting(paired: bool) -> None:
    """On BlueZ the old bond goes over D-Bus, before any connection.

    In pairing mode BRU starts pairing as soon as something connects, so a
    connection only to forget the bond would cancel that pairing.
    """
    fake = FakeBus(
        {"/org/bluez/hci0": True, "/org/bluez/hci1": True}, {_DEVICE: paired}
    )
    message_bus = MagicMock()
    message_bus.return_value.connect = AsyncMock(return_value=fake)
    client = FakeClient(backend_id=BleakBackend.BLUEZ_DBUS)
    with (
        patch.object(pairing, "MessageBus", message_bus),
        _connect(client) as connect,
    ):
        await BruPairing(ble_device()).async_run()
    # Only a paired device is removed; an unpaired one stays known to BlueZ.
    assert fake.removed == ([_DEVICE] if paired else [])
    client.unpair.assert_not_awaited()
    # One connection to pair, one for the check.
    assert connect.await_count == 2


@pytest.mark.parametrize(
    ("code_shown", "reason"), [(False, "pair_refused"), (True, "pair_rejected")]
)
async def test_refused_without_a_code(code_shown: bool, reason: str) -> None:
    """On BlueZ a refusal before any code is told apart from a rejected one."""
    attempt = BruPairing(ble_device())

    async def pair() -> None:
        if code_shown:
            attempt.passkey.set_result(123456)
        raise BleakError("Authentication Failed")

    client = FakeClient(pair=pair, backend_id=BleakBackend.BLUEZ_DBUS)
    with _no_bluez(), _connect(client), pytest.raises(BruPairingError) as err:
        await attempt.async_run()
    assert err.value.reason == reason
