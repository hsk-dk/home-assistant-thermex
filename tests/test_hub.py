"""Tests for ThermexHub WebSocket communication."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import WSMsgType

from custom_components.thermex_api.const import (
    DOMAIN,
)
from custom_components.thermex_api.hub import ThermexAuthError, ThermexHub


async def until(predicate, seconds: float = 5.0) -> None:
    """Wait for a condition instead of sleeping a fixed time (which is flaky when CI is busy)."""
    async with asyncio.timeout(seconds):
        while not predicate():  # noqa: ASYNC110 - polling a plain attribute of the object under test
            await asyncio.sleep(0.01)


class TestThermexHub:
    """Test ThermexHub class."""

    @pytest.fixture
    def mock_hass(self, event_loop):
        """Create a mock HomeAssistant instance."""
        hass = MagicMock()
        hass.data = {}
        hass.loop = event_loop
        # Background tasks are not run in unit tests; close the coroutine cleanly
        hass.async_create_background_task = MagicMock(side_effect=lambda coro, name=None: coro.close())
        return hass

    @pytest.fixture
    def hub_instance(self, mock_hass):
        """Create a ThermexHub instance."""
        hub = ThermexHub(mock_hass, "192.168.1.100", "test_password", "test_entry_id")
        return hub

    def test_hub_initialization(self, hub_instance):
        """Test hub initialization."""
        assert hub_instance._host == "192.168.1.100"
        assert hub_instance._api_key == "test_password"
        assert hub_instance._entry_id == "test_entry_id"
        assert hub_instance.unique_id == "thermex_192_168_1_100"
        assert hub_instance._connection_state == "disconnected"

    def test_device_info(self, hub_instance):
        """Test device info property."""
        device_info = hub_instance.device_info
        assert device_info["identifiers"] == {(DOMAIN, hub_instance.unique_id)}
        assert device_info["manufacturer"] == "Thermex"
        assert device_info["name"] == "Thermex Hood"
        assert device_info["model"] == "ESP-API"  # no IP address in static device data
        assert "192.168.1.100" not in str(device_info)

    def test_protocol_version_property(self, hub_instance):
        """Test protocol version property."""
        assert hub_instance.protocol_version is None
        hub_instance._protocol_version = "1.0"
        assert hub_instance.protocol_version == "1.0"

    @pytest.mark.asyncio
    async def test_connect_success(self, hub_instance):
        """Test successful connection."""
        mock_ws = MagicMock()
        mock_ws.closed = False
        mock_ws.send_json = AsyncMock()
        mock_ws.receive = AsyncMock()
        
        # Mock authentication response
        auth_msg = MagicMock()
        auth_msg.type = WSMsgType.TEXT
        auth_msg.data = json.dumps({"Response": "Authenticate", "Status": 200})
        mock_ws.receive.return_value = auth_msg
        
        mock_session = MagicMock()
        mock_session.ws_connect = AsyncMock(return_value=mock_ws)
        
        with patch("custom_components.thermex_api.hub.async_get_clientsession", return_value=mock_session):
            with patch.object(hub_instance, "_recv_loop", new_callable=AsyncMock):
                with patch.object(hub_instance, "_watchdog_loop", new_callable=AsyncMock):
                    with patch.object(hub_instance, "_request_initial_status", new_callable=AsyncMock):
                        with patch.object(hub_instance, "send_request", new_callable=AsyncMock, return_value={"Status": 200, "Data": {"MajorVersion": 1, "MinorVersion": 0}}):
                            await hub_instance.connect()
        
        assert hub_instance._connection_state == "connected"
        assert hub_instance._ws is not None
        assert hub_instance._session is not None

    @pytest.mark.asyncio
    async def test_connect_authentication_failure(self, hub_instance):
        """Test connection with authentication failure."""
        mock_ws = MagicMock()
        mock_ws.send_json = AsyncMock()
        mock_ws.receive = AsyncMock()
        
        # Mock authentication failure response
        auth_msg = MagicMock()
        auth_msg.type = WSMsgType.TEXT
        auth_msg.data = json.dumps({"Response": "Authenticate", "Status": 401})
        mock_ws.receive.return_value = auth_msg
        
        mock_session = MagicMock()
        mock_session.ws_connect = AsyncMock(return_value=mock_ws)
        
        with patch("custom_components.thermex_api.hub.async_get_clientsession", return_value=mock_session):
            with pytest.raises(ConnectionError, match="Authentication failed"):
                await hub_instance.connect()

    @pytest.mark.asyncio
    async def test_connect_network_error(self, hub_instance):
        """Test connection with network error."""
        mock_session = MagicMock()
        mock_session.ws_connect = AsyncMock(side_effect=Exception("Network error"))
        
        with patch("custom_components.thermex_api.hub.async_get_clientsession", return_value=mock_session):
            with pytest.raises(Exception, match="Network error"):
                await hub_instance.connect()
        
        assert hub_instance._connection_state == "error"
        assert "Network error" in hub_instance.last_error

    @pytest.mark.asyncio
    async def test_send_request_success(self, hub_instance):
        """Test successful send_request."""
        # Setup mock WebSocket
        mock_ws = MagicMock()
        mock_ws.closed = False
        mock_ws.send_json = AsyncMock()
        hub_instance._ws = mock_ws
        hub_instance._last_activity = asyncio.get_event_loop().time()
        
        # Create task that will complete the future
        async def complete_future():
            await asyncio.sleep(0.1)
            fut = hub_instance._pending.get("status")
            if fut and not fut.done():
                fut.set_result({"Response": "Status", "Status": 200, "Data": {}})
        
        completer = asyncio.create_task(complete_future())
        
        response = await hub_instance.send_request("status", {})
        await completer
        
        assert response["Response"] == "Status"
        assert response["Status"] == 200
        assert mock_ws.send_json.called

    @pytest.mark.asyncio
    async def test_send_request_timeout(self, hub_instance):
        """Test send_request timeout."""
        mock_ws = MagicMock()
        mock_ws.closed = False
        mock_ws.send_json = AsyncMock()
        hub_instance._ws = mock_ws
        hub_instance._last_activity = asyncio.get_event_loop().time()
        
        # Don't complete the future, let it timeout
        with pytest.raises(asyncio.TimeoutError):
            await hub_instance.send_request("status", {})

    @pytest.mark.asyncio
    async def test_send_request_when_closing(self, hub_instance):
        """Test send_request raises error when hub is closing."""
        hub_instance._closing = True
        
        with pytest.raises(ConnectionError, match="Hub is closing"):
            await hub_instance.send_request("status", {})

    @pytest.mark.asyncio
    async def test_send_request_with_disconnected_websocket(self, hub_instance):
        """Test send_request when websocket is disconnected."""
        hub_instance._ws = None
        
        # Mock _ensure_connected to raise exception
        with patch.object(hub_instance, "_ensure_connected", new_callable=AsyncMock, side_effect=ConnectionError("Cannot connect")):
            with pytest.raises(ConnectionError, match="Cannot connect"):
                await hub_instance.send_request("status", {})

    @pytest.mark.asyncio
    async def test_recv_loop_handles_response(self, hub_instance):
        """Test receive loop handles response messages."""
        # Create mock message
        msg1 = MagicMock()
        msg1.type = WSMsgType.TEXT
        msg1.data = json.dumps({"Response": "Status", "Status": 200, "Data": {}})

        # Create async generator for messages
        async def mock_message_generator():
            yield msg1

        # Mock WebSocket with proper async iterator
        mock_ws = MagicMock()
        mock_ws.__aiter__ = lambda self: mock_message_generator().__aiter__()
        hub_instance._ws = mock_ws

        # Create a pending future
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        hub_instance._pending["status"] = fut

        # Run receive loop (will process one message then stop when generator exhausted)
        await hub_instance._recv_loop()

        # Check that future was completed
        assert fut.done()
        assert fut.result() == {"Response": "Status", "Status": 200, "Data": {}}
        result = fut.result()
        assert result["Response"] == "Status"

    @pytest.mark.asyncio
    async def test_recv_loop_handles_notify(self, hub_instance, mock_hass):
        """Test receive loop handles notify messages."""
        # Create mock notify message
        msg1 = MagicMock()
        msg1.type = WSMsgType.TEXT
        msg1.data = json.dumps({"Notify": "fan", "Data": {"Fan": {"fanonoff": 1}}})

        # Create async generator for messages
        async def mock_message_generator():
            yield msg1

        # Mock WebSocket with proper async iterator
        mock_ws = MagicMock()
        mock_ws.__aiter__ = lambda self: mock_message_generator().__aiter__()
        hub_instance._ws = mock_ws

        # Mock dispatcher
        with patch("custom_components.thermex_api.hub.async_dispatcher_send") as mock_dispatcher:
            await hub_instance._recv_loop()

            # Verify dispatcher was called
            mock_dispatcher.assert_called_once()
            # Verify it was called with correct arguments (using actual signal value)
            mock_dispatcher.assert_called_with(
                hub_instance._hass, hub_instance.signal, {"Fan": {"fanonoff": 1}}
            )

    @pytest.mark.asyncio
    async def test_recv_loop_handles_error_message(self, hub_instance):
        """Test receive loop handles error messages."""
        # Create mock error message
        msg1 = MagicMock()
        msg1.type = WSMsgType.ERROR
        msg1.data = "WebSocket error"

        # Mock async iterator properly
        mock_ws = AsyncMock()
        async_iter_mock = AsyncMock()
        async_iter_mock.__aiter__.return_value = async_iter_mock
        async_iter_mock.__anext__.side_effect = [msg1, StopAsyncIteration()]
        
        mock_ws.__aiter__.return_value = async_iter_mock
        hub_instance._ws = mock_ws

        await hub_instance._recv_loop()

        assert hub_instance._connection_state == "disconnected"
        # The error message gets logged, but last_error may contain different info
        # Just verify the connection state changed to disconnected
        """Test _ensure_connected when already connected."""
        mock_ws = MagicMock()
        mock_ws.closed = False
        hub_instance._ws = mock_ws
        
        # Should not try to reconnect
        await hub_instance._ensure_connected()
        
        assert hub_instance._ws == mock_ws

    @pytest.mark.asyncio
    async def test_ensure_connected_when_closing(self, hub_instance):
        """Test _ensure_connected raises error when closing."""
        hub_instance._closing = True
        
        with pytest.raises(ConnectionError, match="Hub is closing"):
            await hub_instance._ensure_connected()

    @pytest.mark.asyncio
    async def test_ensure_connected_reconnects(self, hub_instance):
        """Test _ensure_connected performs reconnection."""
        hub_instance._ws = None
        
        # Mock connect method
        with patch.object(hub_instance, "connect", new_callable=AsyncMock):
            await hub_instance._ensure_connected()
            
            assert hub_instance.connect.called

    @pytest.mark.asyncio
    async def test_ensure_connected_max_retries(self, hub_instance):
        """Test _ensure_connected fails after max retries."""
        hub_instance._ws = None
        
        # Mock connect to always fail
        with patch.object(hub_instance, "connect", new_callable=AsyncMock, side_effect=Exception("Connection failed")):
            with pytest.raises(ConnectionError, match="Failed to reconnect"):
                await hub_instance._ensure_connected()

    @pytest.mark.asyncio
    async def test_close_connection(self, hub_instance):
        """Test closing connection."""
        mock_ws = MagicMock()
        mock_ws.close = AsyncMock()
        mock_session = MagicMock()
        mock_session.close = AsyncMock()
        
        hub_instance._ws = mock_ws
        hub_instance._session = mock_session
        
        await hub_instance._close_connection()
        
        assert hub_instance._ws is None
        assert hub_instance._session is None
        assert mock_ws.close.called
        # The aiohttp session is Home Assistant's shared one and must stay open
        assert not mock_session.close.called

    @pytest.mark.asyncio
    async def test_close(self, hub_instance):
        """Test hub close method."""
        # Setup mocks
        mock_ws = MagicMock()
        mock_ws.close = AsyncMock()
        mock_session = MagicMock()
        mock_session.close = AsyncMock()
        
        hub_instance._ws = mock_ws
        hub_instance._session = mock_session
        
        # Create mock tasks
        mock_recv_task = asyncio.create_task(asyncio.sleep(10))
        mock_watchdog_task = asyncio.create_task(asyncio.sleep(10))
        hub_instance._recv_task = mock_recv_task
        hub_instance._watchdog_task = mock_watchdog_task
        
        # Create pending future
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        hub_instance._pending["test"] = fut
        
        await hub_instance.close()
        
        assert hub_instance._closing is True
        assert hub_instance._connection_state == "closed"
        assert hub_instance._ws is None
        assert hub_instance._session is None
        assert len(hub_instance._pending) == 0
        assert fut.done()

    def test_recent_messages_maxlen(self, hub_instance):
        """Test recent messages has max length."""
        # Add more than 10 messages
        for i in range(15):
            hub_instance.recent_messages.append(f"message_{i}")
        
        # Should only keep last 10
        assert len(hub_instance.recent_messages) == 10
        assert "message_14" in hub_instance.recent_messages
        assert "message_0" not in hub_instance.recent_messages

    @pytest.mark.asyncio
    async def test_watchdog_loop_sends_heartbeat(self, hub_instance):
        """Test watchdog loop sends periodic heartbeats."""
        mock_ws = MagicMock()
        mock_ws.closed = False
        hub_instance._ws = mock_ws
        hub_instance._heartbeat_interval = 0.1  # Short interval for testing
        hub_instance._last_activity = asyncio.get_event_loop().time()
        
        # Mock send_request
        with patch.object(hub_instance, "send_request", new_callable=AsyncMock):
            watchdog = asyncio.create_task(hub_instance._watchdog_loop())
            await until(lambda: hub_instance.send_request.call_count >= 1)
            hub_instance._closing = True
            await asyncio.wait_for(watchdog, timeout=5)
            
            # Should have sent at least one heartbeat
            assert hub_instance.send_request.call_count >= 1

    @pytest.mark.asyncio
    async def test_watchdog_detects_timeout(self, hub_instance):
        """Test watchdog detects connection timeout."""
        mock_ws = MagicMock()
        mock_ws.closed = False
        hub_instance._ws = mock_ws
        hub_instance._heartbeat_interval = 0.1
        hub_instance._connection_timeout = 0.2
        hub_instance._last_activity = 0  # Very old activity
        
        # Mock ensure_connected
        with patch.object(hub_instance, "_ensure_connected", new_callable=AsyncMock):
            watchdog = asyncio.create_task(hub_instance._watchdog_loop())
            await until(lambda: hub_instance._ensure_connected.call_count >= 1)
            hub_instance._closing = True
            await asyncio.wait_for(watchdog, timeout=5)
            
            # Should have tried to reconnect
            assert hub_instance._ensure_connected.call_count >= 1

    @pytest.mark.asyncio
    async def test_watchdog_handles_closed_websocket(self, hub_instance):
        """Test watchdog handles closed websocket."""
        mock_ws = MagicMock()
        mock_ws.closed = True
        hub_instance._ws = mock_ws
        hub_instance._heartbeat_interval = 0.1
        hub_instance._last_activity = asyncio.get_event_loop().time()
        
        with patch.object(hub_instance, "_ensure_connected", new_callable=AsyncMock):
            watchdog = asyncio.create_task(hub_instance._watchdog_loop())
            await until(lambda: hub_instance._ensure_connected.called)
            hub_instance._closing = True
            await asyncio.wait_for(watchdog, timeout=5)
            
            # Should have tried to reconnect
            assert hub_instance._ensure_connected.called

    @pytest.mark.asyncio
    async def test_protocol_version_parsing_major_minor(self, hub_instance):
        """Test protocol version parsing with MajorVersion/MinorVersion."""
        mock_response = {
            "Status": 200,
            "Data": {"MajorVersion": 1, "MinorVersion": 1}
        }
        
        # Simulate what connect() does
        hub_instance._protocol_version = None
        data = mock_response.get("Data", {})
        if "MajorVersion" in data and "MinorVersion" in data:
            major = data["MajorVersion"]
            minor = data["MinorVersion"]
            hub_instance._protocol_version = f"{major}.{minor}"
        
        assert hub_instance._protocol_version == "1.1"

    @pytest.mark.asyncio
    async def test_protocol_version_parsing_version_string(self, hub_instance):
        """Test protocol version parsing with Version string."""
        mock_response = {
            "Status": 200,
            "Data": {"Version": "1.0"}
        }
        
        # Simulate what connect() does
        hub_instance._protocol_version = None
        data = mock_response.get("Data", {})
        if "Version" in data:
            hub_instance._protocol_version = data["Version"]
        
        assert hub_instance._protocol_version == "1.0"

    @pytest.mark.asyncio
    async def test_concurrent_reconnection_prevention(self, hub_instance):
        """Test that concurrent reconnections are prevented."""
        hub_instance._ws = None
        
        # Simulate reconnection in progress by locking the reconnect_lock
        await hub_instance._reconnect_lock.acquire()
        
        try:
            # Should wait and timeout since lock is held
            with patch.object(hub_instance, "connect", new_callable=AsyncMock) as mock_connect:
                with pytest.raises(ConnectionError, match="Reconnection timeout"):
                    await hub_instance._ensure_connected()
                
                # Should not have called connect since lock was held
                assert mock_connect.call_count == 0
        finally:
            hub_instance._reconnect_lock.release()

    def test_connection_state_tracking(self, hub_instance):
        """Test connection state is properly tracked."""
        assert hub_instance._connection_state == "disconnected"
        
        hub_instance._connection_state = "connected"
        assert hub_instance._connection_state == "connected"
        
        hub_instance._connection_state = "error"
        assert hub_instance._connection_state == "error"

    def test_pending_requests_cleanup(self, hub_instance):
        """Test pending requests are properly tracked and cleaned."""
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        hub_instance._pending["test"] = fut
        
        assert "test" in hub_instance._pending
        
        removed = hub_instance._pending.pop("test", None)
        assert removed == fut
        assert "test" not in hub_instance._pending
    @pytest.mark.asyncio
    async def test_reconnection_event_signals_waiters(self, hub_instance):
        """Test that reconnection event properly signals waiting tasks."""
        hub_instance._ws = None
        
        # Mock successful connection
        mock_ws = MagicMock()
        mock_ws.closed = False
        
        async def mock_connect():
            hub_instance._ws = mock_ws
        
        with patch.object(hub_instance, "connect", side_effect=mock_connect):
            # Start reconnection in background
            reconnect_task = asyncio.create_task(hub_instance._ensure_connected())
            
            # Give it a moment to acquire lock
            await asyncio.sleep(0.1)
            
            # Now try to connect from another task - should wait for event
            await hub_instance._ensure_connected()
            
            # Both should succeed
            await reconnect_task
            assert hub_instance._ws == mock_ws

    @pytest.mark.asyncio
    async def test_wait_for_reconnection_timeout(self, hub_instance):
        """Test that waiting for reconnection times out properly."""
        hub_instance._ws = None
        
        # Acquire lock but don't set event (simulates hanging reconnection)
        await hub_instance._reconnect_lock.acquire()
        
        try:
            with pytest.raises(ConnectionError, match="Reconnection timeout"):
                await hub_instance._wait_for_reconnection()
        finally:
            hub_instance._reconnect_lock.release()

    @pytest.mark.asyncio
    async def test_perform_reconnection_with_retries(self, hub_instance):
        """Test that _perform_reconnection retries on failure."""
        attempts = []
        
        async def mock_connect():
            attempts.append(1)
            if len(attempts) < 3:
                raise ConnectionError(f"Attempt {len(attempts)} failed")
            # Third attempt succeeds
            hub_instance._ws = MagicMock()
            hub_instance._ws.closed = False
        
        with patch.object(hub_instance, "connect", side_effect=mock_connect):
            with patch.object(hub_instance, "_reconnect_delay", 0.01):  # Speed up test
                await hub_instance._perform_reconnection()
        
        # Should have tried 3 times
        assert len(attempts) == 3

    @pytest.mark.asyncio
    async def test_perform_reconnection_max_attempts(self, hub_instance):
        """Test that _perform_reconnection fails after max attempts."""
        async def mock_connect():
            raise ConnectionError("Connection failed")
        
        with patch.object(hub_instance, "connect", side_effect=mock_connect):
            with patch.object(hub_instance, "_reconnect_delay", 0.01):
                with pytest.raises(ConnectionError, match="Failed to reconnect after"):
                    await hub_instance._perform_reconnection()

    @pytest.mark.asyncio
    async def test_close_during_reconnection_wait(self, hub_instance):
        """Test that closing hub while waiting for reconnection works."""
        hub_instance._ws = None
        
        # Acquire lock (simulate reconnection in progress)
        await hub_instance._reconnect_lock.acquire()
        
        async def wait_and_close():
            await asyncio.sleep(0.1)
            hub_instance._closing = True
            hub_instance._reconnect_event.set()  # Unblock waiter
            hub_instance._reconnect_lock.release()
        
        close_task = asyncio.create_task(wait_and_close())
        
        # This should eventually succeed or raise due to closing
        try:
            await hub_instance._wait_for_reconnection()
        except ConnectionError:
            pass  # Expected if connection still dead
        
        await close_task
        assert hub_instance._closing

class TestThermexHubLifecycle:
    """Regression tests for connection cleanup and request queueing."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        return ThermexHub(hass, "192.168.1.100", "pw", "entry")

    @pytest.mark.asyncio
    async def test_failed_connect_closes_websocket(self, hub):
        """If authentication fails, no websocket/session may be left open."""
        ws = MagicMock()
        ws.closed = False
        ws.close = AsyncMock()
        ws.send_json = AsyncMock()
        ws.receive = AsyncMock(return_value=MagicMock(type=WSMsgType.CLOSED))
        session = MagicMock()
        session.ws_connect = AsyncMock(return_value=ws)
        session.close = AsyncMock()

        with patch("custom_components.thermex_api.hub.async_get_clientsession", return_value=session):
            with pytest.raises(ConnectionError):
                await hub.connect()

        ws.close.assert_awaited()
        session.close.assert_not_called()  # shared HA session is never closed
        assert hub._ws is None
        assert hub._session is None

    @pytest.mark.asyncio
    async def test_same_type_requests_are_serialized(self, hub):
        """Two concurrent requests of one type must not overlap (replies are matched by name)."""
        active = 0
        max_active = 0

        async def fake_send(request, body, resend_if_lost):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.01)
            active -= 1
            return {"Status": 200}

        hub._send_request = fake_send
        await asyncio.gather(
            hub.send_request("Update", {"Light": {}}),
            hub.send_request("Update", {"Fan": {}}),
        )
        assert max_active == 1

    @pytest.mark.asyncio
    async def test_different_type_requests_run_concurrently(self, hub):
        """Requests of different types are not blocked by each other."""
        started = []

        async def fake_send(request, body, resend_if_lost):
            started.append(request)
            await asyncio.sleep(0.01)
            return {"Status": 200}

        hub._send_request = fake_send
        await asyncio.gather(
            hub.send_request("Update", {}),
            hub.send_request("Status", {}),
        )
        assert sorted(started) == ["Status", "Update"]


class TestThermexHubAuth:
    """Rejected passwords are reported distinctly and stop reconnecting."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        return ThermexHub(hass, "192.168.1.100", "pw", "entry")

    @pytest.mark.asyncio
    async def test_rejected_password_raises_auth_error(self, hub):
        ws = MagicMock()
        ws.closed = False
        ws.close = AsyncMock()
        ws.send_json = AsyncMock()
        ws.receive = AsyncMock(return_value=MagicMock(
            type=WSMsgType.TEXT, data=json.dumps({"Response": "Authenticate", "Status": 401})
        ))
        session = MagicMock()
        session.ws_connect = AsyncMock(return_value=ws)

        with patch("custom_components.thermex_api.hub.async_get_clientsession", return_value=session):
            with pytest.raises(ThermexAuthError):
                await hub.connect()

        ws.close.assert_awaited()

    @pytest.mark.asyncio
    async def test_reconnect_auth_failure_notifies_and_stops(self, hub):
        callback = MagicMock()
        hub.on_auth_failure = callback

        with patch.object(hub, "connect", AsyncMock(side_effect=ThermexAuthError("nope"))) as connect:
            with pytest.raises(ThermexAuthError):
                await hub._perform_reconnection()

        connect.assert_awaited_once()  # no retries with a wrong password
        callback.assert_called_once()
        with pytest.raises(ThermexAuthError):
            await hub._ensure_connected()  # and no further attempts later


class TestThermexHubUpdates:
    """send_update checks the status code and reads the state back."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        return ThermexHub(hass, "192.168.1.100", "pw", "entry")

    @pytest.mark.asyncio
    async def test_update_ok_reads_status_back(self, hub):
        calls = []

        async def fake_send(request, body):
            calls.append(request)
            return {"Status": 200}

        hub.send_request = fake_send
        await hub.send_update({"Light": {"lightonoff": 1, "lightbrightness": 50}})

        assert calls == ["Update", "status"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 500])
    async def test_update_error_status_raises(self, hub, status):
        from custom_components.thermex_api.hub import ThermexRequestError

        calls = []

        async def fake_send(request, body):
            calls.append(request)
            return {"Status": status}

        hub.send_request = fake_send
        with pytest.raises(ThermexRequestError):
            await hub.send_update({"Light": {"lightonoff": 1}})

        assert calls == ["Update"]  # no read-back after a rejected update

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fan", [{"fanonoff": 1, "fanspeed": 1}, {"fanonoff": 1, "fanspeed": 3}])
    async def test_fan_on_answered_400_but_applied_is_accepted(self, hub, fan):
        """Real hood: every Update that turns the fan on or sets a speed answers 400 but is carried out."""
        calls = []

        async def fake_send(request, body):
            calls.append(request)
            if request == "Update":
                return {"Response": "Update", "Status": 400}
            return {"Response": "Status", "Status": 200, "Data": {"Fan": dict(fan)}}

        hub.send_request = fake_send
        resp = await hub.send_update({"Fan": dict(fan)})

        assert resp["Status"] == 400
        assert calls == ["Update", "status"]

    @pytest.mark.asyncio
    async def test_fan_400_not_applied_still_raises(self, hub):
        from custom_components.thermex_api.hub import ThermexRequestError

        async def fake_send(request, body):
            if request == "Update":
                return {"Status": 400}
            return {"Status": 200, "Data": {"Fan": {"fanonoff": 0, "fanspeed": 0}}}

        hub.send_request = fake_send
        with pytest.raises(ThermexRequestError):
            await hub.send_update({"Fan": {"fanonoff": 1, "fanspeed": 2}})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [401, 500])
    async def test_only_400_can_mean_applied(self, hub, status):
        """The state may already match: another error is still an error."""
        from custom_components.thermex_api.hub import ThermexRequestError

        async def fake_send(request, body):
            if request == "Update":
                return {"Status": status}
            return {"Status": 200, "Data": {"Fan": {"fanonoff": 1, "fanspeed": 2}}}

        hub.send_request = fake_send
        with pytest.raises(ThermexRequestError):
            await hub.send_update({"Fan": {"fanonoff": 1, "fanspeed": 2}})

    @pytest.mark.asyncio
    async def test_fan_400_with_failed_readback_raises(self, hub):
        from custom_components.thermex_api.hub import ThermexRequestError

        async def fake_send(request, body):
            if request == "status":
                raise TimeoutError
            return {"Status": 400}

        hub.send_request = fake_send
        with pytest.raises(ThermexRequestError):
            await hub.send_update({"Fan": {"fanonoff": 1, "fanspeed": 2}})

    @pytest.mark.asyncio
    async def test_light_400_is_never_second_guessed(self, hub):
        """Other devices keep the strict rule: the fan exemption does not apply to a mixed or light update."""
        from custom_components.thermex_api.hub import ThermexRequestError

        calls = []

        async def fake_send(request, body):
            calls.append(request)
            return {"Status": 400, "Data": {"Fan": {"fanonoff": 1, "fanspeed": 1}, "Light": {"lightonoff": 1}}}

        hub.send_request = fake_send
        with pytest.raises(ThermexRequestError):
            await hub.send_update({"Light": {"lightonoff": 1}})
        with pytest.raises(ThermexRequestError):
            await hub.send_update({"Fan": {"fanonoff": 1, "fanspeed": 1}, "Light": {"lightonoff": 1}})

        assert "status" not in calls

    @pytest.mark.asyncio
    async def test_readback_failure_is_not_fatal(self, hub):
        async def fake_send(request, body):
            if request == "status":
                raise TimeoutError
            return {"Status": 200}

        hub.send_request = fake_send
        resp = await hub.send_update({"Light": {"lightonoff": 1}})

        assert resp == {"Status": 200}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status,expected", [(401, "auth"), (400, "conn"), (500, "conn")])
    async def test_only_401_is_an_auth_error(self, hub, status, expected):
        ws = MagicMock()
        ws.closed = False
        ws.close = AsyncMock()
        ws.send_json = AsyncMock()
        ws.receive = AsyncMock(return_value=MagicMock(
            type=WSMsgType.TEXT, data=json.dumps({"Response": "Authenticate", "Status": status})
        ))
        session = MagicMock()
        session.ws_connect = AsyncMock(return_value=ws)

        with patch("custom_components.thermex_api.hub.async_get_clientsession", return_value=session):
            with pytest.raises(ConnectionError) as exc:
                await hub.connect()

        assert isinstance(exc.value, ThermexAuthError) == (expected == "auth")


class TestThermexHubAvailability:
    """Per-hood signals and one-time loss/recovery handling."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hass.async_create_background_task = MagicMock(side_effect=lambda coro, name=None: coro.close())
        return ThermexHub(hass, "192.168.1.100", "pw", "entry-a")

    def test_signals_are_scoped_per_config_entry(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        a = ThermexHub(hass, "10.0.0.1", "pw", "entry-a")
        b = ThermexHub(hass, "10.0.0.2", "pw", "entry-b")

        assert a.signal != b.signal
        assert a.availability_signal != b.availability_signal
        assert "entry-a" in a.signal

    def test_available_only_when_connected(self, hub):
        assert hub.available is False
        hub._set_connection_state("connected")
        assert hub.available is True
        hub._set_connection_state("disconnected")
        assert hub.available is False

    def test_every_state_change_notifies_entities_once(self, hub):
        with patch("custom_components.thermex_api.hub.async_dispatcher_send") as send:
            hub._set_connection_state("connected")
            hub._set_connection_state("connected")  # no change
            hub._set_connection_state("disconnected")
            hub._set_connection_state("error")  # still unavailable, but the state shown changed

        assert [c.args[1] for c in send.call_args_list] == [hub.availability_signal] * 3

    def test_loss_and_recovery_logged_once(self, hub, caplog):
        import logging

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            with caplog.at_level(logging.INFO, logger="custom_components.thermex_api.hub"):
                hub._set_connection_state("connected")
                hub.last_error = "boom"
                hub._set_connection_state("disconnected")
                hub._set_connection_state("error")
                hub._set_connection_state("disconnected")
                hub._set_connection_state("connected")

        messages = [r.getMessage() for r in caplog.records]
        assert sum("restored" in m for m in messages) == 2  # first connect + recovery
        assert sum("lost" in m for m in messages) == 1

    def test_no_loss_warning_while_closing(self, hub, caplog):
        import logging

        hub._set_connection_state("connected")
        hub._closing = True
        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            with caplog.at_level(logging.INFO, logger="custom_components.thermex_api.hub"):
                hub._set_connection_state("closed")

        assert not [r for r in caplog.records if "lost" in r.getMessage()]

    @pytest.mark.asyncio
    async def test_notifications_use_the_entry_signal(self, hub):
        msg = MagicMock()
        msg.type = WSMsgType.TEXT
        msg.data = json.dumps({"Notify": "fan", "Data": {"Fan": {"fanonoff": 1}}})

        async def gen():
            yield msg

        ws = MagicMock()
        ws.__aiter__ = lambda self: gen().__aiter__()
        hub._ws = ws

        with patch("custom_components.thermex_api.hub.async_dispatcher_send") as send:
            await hub._recv_loop()

        assert send.call_args_list[0].args[1] == hub.signal


class TestThermexHubIdentity:
    def test_stable_id_is_used_when_given(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hub = ThermexHub(hass, "10.0.0.9", "pw", "entry", "thermex_abc123")

        assert hub.unique_id == "thermex_abc123"
        assert hub.device_info["identifiers"] == {(DOMAIN, "thermex_abc123")}

    def test_changing_host_does_not_change_ids(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        before = ThermexHub(hass, "10.0.0.1", "pw", "entry", "thermex_abc123")
        after = ThermexHub(hass, "10.0.0.2", "pw", "entry", "thermex_abc123")

        assert before.unique_id == after.unique_id

    def test_legacy_fallback_matches_old_ids(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hub = ThermexHub(hass, "192.168.1.100", "pw", "entry")

        assert hub.unique_id == "thermex_192_168_1_100"


class TestThermexHubClose:
    """What happens when the hood closes the connection."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hass.async_create_background_task = MagicMock(side_effect=lambda coro, name=None: coro.close())
        return ThermexHub(hass, "192.168.1.100", "pw", "entry")

    @staticmethod
    def _ws(close_code=1006, exception=None, messages=()):
        async def gen():
            for m in messages:
                yield m

        ws = MagicMock()
        ws.closed = True
        ws.close_code = close_code
        ws.exception = MagicMock(return_value=exception)
        ws.__aiter__ = lambda self: gen().__aiter__()
        return ws

    @pytest.mark.asyncio
    async def test_close_code_is_recorded_and_logged(self, hub, caplog):
        import logging

        hub._set_connection_state("connected")
        hub._ws = self._ws(close_code=1001)

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            with caplog.at_level(logging.WARNING, logger="custom_components.thermex_api.hub"):
                await hub._recv_loop()

        assert hub.last_error == "Connection closed by the hood (close code 1001)"
        assert any("1001" in r.getMessage() and "lost" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_transport_error_is_included(self, hub):
        hub._ws = self._ws(close_code=1006, exception=ConnectionResetError("reset by peer"))

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        assert "1006" in hub.last_error and "reset by peer" in hub.last_error

    @pytest.mark.asyncio
    async def test_reconnects_immediately_when_the_stream_ends(self, hub):
        hub._ws = self._ws()

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        hub._hass.async_create_background_task.assert_called_once()
        assert hub._hass.async_create_background_task.call_args.args[1] == "thermex_api_reconnect_entry"

    @pytest.mark.asyncio
    async def test_no_reconnect_while_closing(self, hub):
        hub._ws = self._ws()
        hub._closing = True

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        hub._hass.async_create_background_task.assert_not_called()
        assert hub.last_error is None

    @pytest.mark.asyncio
    async def test_no_reconnect_if_socket_was_already_replaced(self, hub):
        old, new = self._ws(), self._ws()
        hub._ws = old

        async def swap_then_end():
            hub._ws = new  # a reconnect finished while the old loop was winding down
            return
            yield  # pragma: no cover

        old.__aiter__ = lambda self: swap_then_end().__aiter__()

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        hub._hass.async_create_background_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_websocket_error_keeps_its_own_message(self, hub):
        msg = MagicMock(type=WSMsgType.ERROR, data="boom")
        hub._ws = self._ws(messages=[msg])

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        assert hub.last_error == "WebSocket error: boom"

    @pytest.mark.asyncio
    async def test_reconnect_now_reconnects_and_swallows_failures(self, hub):
        with patch.object(hub, "_ensure_connected", AsyncMock()) as ensure:
            await hub._reconnect_now()
        ensure.assert_awaited_once()

        with patch.object(hub, "_ensure_connected", AsyncMock(side_effect=ConnectionError("down"))):
            await hub._reconnect_now()  # must not raise: the watchdog retries


class TestPendingRequestsOnReconnect:
    """A request sent on a socket that closes is re-sent on the new one at once."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hass.async_create_background_task = MagicMock(side_effect=lambda coro, name=None: coro.close())
        return ThermexHub(hass, "192.168.1.100", "pw", "entry")

    @staticmethod
    def _ws():
        ws = MagicMock()
        ws.closed = False
        ws.send_json = AsyncMock()
        return ws

    @pytest.mark.asyncio
    async def test_request_is_resent_without_waiting_for_the_timeout(self, hub):
        old_ws, new_ws = self._ws(), self._ws()
        hub._ws = old_ws
        hub._closing = False

        calls = []

        async def reconnect():
            calls.append(1)
            if len(calls) > 1:  # the first call is the plain "is it open" check
                hub._ws = new_ws

        hub._ensure_connected = AsyncMock(side_effect=reconnect)

        async def drop_then_answer():
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            hub._release_pending()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            hub._pending["status"].set_result({"Response": "Status", "Status": 200})

        task = asyncio.ensure_future(drop_then_answer())
        with patch("custom_components.thermex_api.hub.WEBSOCKET_REQUEST_TIMEOUT", 5):
            resp = await asyncio.wait_for(hub._send_request("status", {}), timeout=1)
        await task

        assert resp["Status"] == 200
        assert old_ws.send_json.await_count == 1
        assert new_ws.send_json.await_count == 1

    @pytest.mark.asyncio
    async def test_second_loss_gives_up_with_connection_error(self, hub):
        hub._ws = self._ws()
        hub._closing = False
        hub._ensure_connected = AsyncMock()

        async def drop_twice():
            for _ in range(2):
                for _ in range(4):
                    await asyncio.sleep(0)
                hub._release_pending()

        task = asyncio.ensure_future(drop_twice())
        with pytest.raises(ConnectionError, match="Connection lost"):
            await asyncio.wait_for(hub._send_request("status", {}), timeout=1)
        await task

        assert hub._pending == {}

    @pytest.mark.asyncio
    async def test_recv_loop_releases_requests_of_its_own_socket(self, hub):
        async def gen():
            return
            yield

        ws = MagicMock()
        ws.closed = True
        ws.close_code = 1006
        ws.exception = MagicMock(return_value=None)
        ws.__aiter__ = lambda self: gen().__aiter__()
        hub._ws = ws
        fut = asyncio.get_running_loop().create_future()
        hub._pending["status"] = fut

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        assert fut.done()
        with pytest.raises(Exception) as exc:
            fut.result()
        assert type(exc.value).__name__ == "_ConnectionLost"

    @pytest.mark.asyncio
    async def test_recv_loop_of_a_replaced_socket_leaves_new_requests_alone(self, hub):
        newer = MagicMock()

        async def gen():
            hub._ws = newer  # a reconnect replaced this socket while it was closing
            return
            yield

        old = MagicMock()
        old.closed = True
        old.close_code = 1006
        old.exception = MagicMock(return_value=None)
        old.__aiter__ = lambda self: gen().__aiter__()
        hub._ws = old
        fut = asyncio.get_running_loop().create_future()
        hub._pending["status"] = fut

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        assert not fut.done()


class TestThermexHubTimeouts:
    """A hood that stops answering must not block setup or the config flow."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        return ThermexHub(hass, "192.168.1.100", "pw", "entry")

    @pytest.mark.asyncio
    async def test_no_reply_to_authenticate_times_out(self, hub):
        async def never(*args, **kwargs):
            await asyncio.sleep(3600)

        ws = MagicMock()
        ws.closed = False
        ws.close = AsyncMock()
        ws.send_json = AsyncMock()
        ws.receive = never
        session = MagicMock()
        session.ws_connect = AsyncMock(return_value=ws)

        with patch("custom_components.thermex_api.hub.async_get_clientsession", return_value=session), \
             patch("custom_components.thermex_api.hub.WEBSOCKET_REQUEST_TIMEOUT", 0.05):
            with pytest.raises(ConnectionError, match="Authentication send/receive failed"):
                await hub.connect()

        ws.close.assert_awaited()
        assert hub.last_error and "TimeoutError" in hub.last_error

    @pytest.mark.asyncio
    async def test_connect_that_never_completes_times_out(self, hub):
        async def never(*args, **kwargs):
            await asyncio.sleep(3600)

        session = MagicMock()
        session.ws_connect = never

        with patch("custom_components.thermex_api.hub.async_get_clientsession", return_value=session), \
             patch("custom_components.thermex_api.hub.WEBSOCKET_REQUEST_TIMEOUT", 0.05):
            with pytest.raises(TimeoutError):
                await hub.connect()

        assert hub.last_error == "TimeoutError"


class TestThermexHubCommandErrors:
    """Connection problems while sending a command are translated, not raw."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        return ThermexHub(hass, "192.168.1.100", "pw", "entry")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [ConnectionError("down"), TimeoutError()])
    async def test_connection_errors_become_a_translated_error(self, hub, error):
        from custom_components.thermex_api.hub import ThermexRequestError

        hub.send_request = AsyncMock(side_effect=error)

        with pytest.raises(ThermexRequestError) as exc:
            await hub.send_update({"Light": {"lightonoff": 1}})

        assert exc.value.translation_key == "cannot_connect"
        assert exc.value.translation_placeholders == {"host": "192.168.1.100"}


class TestThermexHubReconnectPause:
    """A connection the hood closes right after opening is not reopened in a tight loop."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hass.async_create_background_task = MagicMock(side_effect=lambda coro, name=None: None)
        hub = ThermexHub(hass, "192.168.1.100", "pw", "entry")
        hub._reconnect_now = MagicMock(return_value=None)
        return hub

    @staticmethod
    def _ws():
        async def gen():
            return
            yield  # pragma: no cover

        ws = MagicMock()
        ws.closed = True
        ws.close_code = 1006
        ws.exception = MagicMock(return_value=None)
        ws.__aiter__ = lambda self: gen().__aiter__()
        return ws

    @pytest.mark.asyncio
    async def test_short_lived_connection_waits_before_reconnecting(self, hub, event_loop):
        from custom_components.thermex_api.const import MIN_CONNECTION_LIFETIME_PAUSE

        hub._ws = self._ws()
        hub._connected_at = event_loop.time()

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        hub._reconnect_now.assert_called_once_with(MIN_CONNECTION_LIFETIME_PAUSE)

    @pytest.mark.asyncio
    async def test_the_pause_doubles_while_the_hood_keeps_closing_up_to_a_limit(self, hub, event_loop):
        pauses = []
        for _ in range(7):
            hub._ws = self._ws()
            hub._connected_at = event_loop.time()
            hub._reconnect_now.reset_mock()
            with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
                await hub._recv_loop()
            pauses.append(hub._reconnect_now.call_args.args[0])

        assert pauses == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0]

    @pytest.mark.asyncio
    async def test_a_connection_that_holds_ends_the_backoff(self, hub, event_loop):
        for _ in range(3):
            hub._ws = self._ws()
            hub._connected_at = event_loop.time()
            with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
                await hub._recv_loop()
        assert hub._quick_closes == 3

        hub._ws = self._ws()
        hub._connected_at = event_loop.time() - 600  # lived for ten minutes
        hub._reconnect_now.reset_mock()
        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        hub._reconnect_now.assert_called_once_with(0.0)
        assert hub._quick_closes == 0

    @pytest.mark.asyncio
    async def test_a_socket_that_was_replaced_does_not_count(self, hub, event_loop):
        old = self._ws()
        newer = MagicMock()

        async def gen():
            hub._ws = newer  # a reconnect has already replaced this socket
            return
            yield  # pragma: no cover

        old.__aiter__ = lambda self: gen().__aiter__()
        hub._ws = old
        hub._connected_at = event_loop.time()

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        assert hub._quick_closes == 0
        hub._reconnect_now.assert_not_called()

    @pytest.mark.asyncio
    async def test_it_is_only_loud_the_first_times(self, hub, event_loop, caplog):
        import logging

        caplog.set_level(logging.DEBUG, logger="custom_components.thermex_api.hub")
        for _ in range(6):
            hub._ws = self._ws()
            hub._connected_at = event_loop.time()
            hub._connection_state = "connected"
            with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
                await hub._recv_loop()

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        # "lost" twice, then once that it keeps happening, then only debug
        assert [("lost" in r.getMessage(), "keeps closing" in r.getMessage()) for r in warnings] == [
            (True, False), (True, False), (False, True),
        ]

    @pytest.mark.asyncio
    async def test_long_lived_connection_reconnects_at_once(self, hub, event_loop):
        hub._ws = self._ws()
        hub._connected_at = event_loop.time() - 600

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"):
            await hub._recv_loop()

        hub._reconnect_now.assert_called_once_with(0.0)

    @pytest.mark.asyncio
    async def test_reconnect_now_sleeps_for_the_pause(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hub = ThermexHub(hass, "192.168.1.100", "pw", "entry")
        hub._ensure_connected = AsyncMock()

        with patch("custom_components.thermex_api.hub.asyncio.sleep", new=AsyncMock()) as sleep:
            await hub._reconnect_now(5)

        sleep.assert_awaited_once_with(5)
        hub._ensure_connected.assert_awaited_once()


class TestThermexHubStatusFlow:
    """Status and Notify data reach the coordinator as one dispatch."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hass.async_create_background_task = MagicMock(side_effect=lambda coro, name=None: coro.close())
        return ThermexHub(hass, "192.168.1.100", "pw", "entry")

    @staticmethod
    def _ws(*payloads):
        async def gen():
            for payload in payloads:
                yield MagicMock(type=WSMsgType.TEXT, data=json.dumps(payload))

        ws = MagicMock()
        ws.closed = True
        ws.close_code = 1000
        ws.exception = MagicMock(return_value=None)
        ws.__aiter__ = lambda self: gen().__aiter__()
        return ws

    @pytest.mark.asyncio
    async def test_a_status_is_dispatched_once_with_all_sections(self, hub):
        data = {"Fan": {"fanonoff": 1}, "Light": {"lightonoff": 0}, "Decolight": {"decolightonoff": 0}}
        hub._ws = self._ws({"Response": "Status", "Status": 200, "Data": data})
        hub._closing = True

        with patch("custom_components.thermex_api.hub.async_dispatcher_send") as send:
            await hub._recv_loop()

        data_calls = [c for c in send.call_args_list if c.args[1] == hub.signal]
        assert [c.args[2] for c in data_calls] == [data]
        assert hub.last_status["Data"] == data

    @pytest.mark.asyncio
    async def test_initial_status_is_just_a_status_request(self, hub):
        hub.send_request = AsyncMock(return_value={"Status": 200, "Data": {}})

        await hub._request_initial_status()

        hub.send_request.assert_awaited_once_with("status", {}, resend_if_lost=False)

    @pytest.mark.asyncio
    async def test_failed_initial_status_is_not_fatal(self, hub):
        hub.send_request = AsyncMock(side_effect=TimeoutError())

        await hub._request_initial_status()  # logged, not raised

    def test_connection_state_and_host_are_public(self, hub):
        assert (hub.host, hub.connection_state) == ("192.168.1.100", "disconnected")
        hub._set_connection_state("connected")
        assert hub.connection_state == "connected"

    def test_diagnostics_never_contain_the_password(self, hub):
        hub.recent_messages.extend(f"m{i}" for i in range(8))
        hub._pending["status"] = MagicMock()
        hub._protocol_version = "1.1"

        info = hub.diagnostics()

        assert info["host"] == "192.168.1.100"
        assert info["pending_requests"] == ["status"]
        assert info["protocol_version"] == "1.1"
        assert info["websocket_connected"] is False
        assert info["recent_messages"] == ["m3", "m4", "m5", "m6", "m7"]
        assert "pw" not in str(info)


class TestThermexHubDeadConnection:
    """A hood that lost power sends no close frame: the socket looks open but nothing comes back."""

    @pytest.fixture
    def hub(self, event_loop):
        hass = MagicMock()
        hass.loop = event_loop
        hub = ThermexHub(hass, "192.168.1.100", "pw", "entry")
        hub._connection_state = "connected"
        return hub

    @staticmethod
    def _open_ws():
        ws = MagicMock()
        ws.closed = False
        ws.send_json = AsyncMock()
        ws.close = AsyncMock()
        return ws

    @pytest.mark.asyncio
    async def test_sending_does_not_count_as_activity(self, hub):
        hub._ws = self._open_ws()
        hub._last_activity = 5.0

        with patch.object(hub, "_ensure_connected", AsyncMock()), \
                patch("custom_components.thermex_api.hub.WEBSOCKET_REQUEST_TIMEOUT", 0.01):
            with pytest.raises(TimeoutError):
                await hub.send_request("status", {})

        assert hub._last_activity == 5.0  # only what the hood sends counts

    @pytest.mark.asyncio
    async def test_a_silent_hood_is_marked_unavailable_and_reconnected(self, hub):
        hub._ws = self._open_ws()
        hub._heartbeat_interval = 0.05
        hub._connection_timeout = 0.1
        hub._last_activity = 0  # nothing from the hood for a long time
        states = []
        real_set = hub._set_connection_state
        hub._set_connection_state = lambda s: (states.append(s), real_set(s))[1]

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"), \
                patch.object(hub, "_ensure_connected", AsyncMock()) as ensure:
            task = asyncio.create_task(hub._watchdog_loop())
            await asyncio.sleep(0.2)
            hub._closing = True
            await task

        assert states[0] == "disconnected"
        assert "No activity from the hood" in hub.last_error
        assert hub._ws is None  # the dead socket was dropped
        ensure.assert_awaited()

    @pytest.mark.asyncio
    async def test_unanswered_heartbeats_in_a_row_reconnect(self, hub):
        hub._ws = self._open_ws()
        hub._heartbeat_interval = 0.05
        hub._last_activity = asyncio.get_event_loop().time() + 1000  # recent, so only the heartbeats count

        with patch("custom_components.thermex_api.hub.async_dispatcher_send"), \
                patch.object(hub, "send_request", AsyncMock(side_effect=TimeoutError("no answer"))), \
                patch.object(hub, "_ensure_connected", AsyncMock()) as ensure:
            task = asyncio.create_task(hub._watchdog_loop())
            await asyncio.sleep(0.5)
            hub._closing = True
            await task

        assert hub.available is False
        assert "did not answer 2 heartbeats" in hub.last_error
        ensure.assert_awaited()

    @pytest.mark.asyncio
    async def test_one_missed_heartbeat_is_tolerated(self, hub):
        hub._ws = self._open_ws()
        hub._missed_heartbeats = 0
        hub._heartbeat_interval = 0.05
        hub._last_activity = asyncio.get_event_loop().time() + 1000
        answers = iter([TimeoutError("no answer"), {"Status": 200}])

        async def send_request(*args):
            result = next(answers, {"Status": 200})
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(hub, "send_request", send_request), \
                patch.object(hub, "_ensure_connected", AsyncMock()) as ensure:
            task = asyncio.create_task(hub._watchdog_loop())
            await asyncio.sleep(0.3)
            hub._closing = True
            await task

        assert hub.available is True
        assert hub._missed_heartbeats == 0
        ensure.assert_not_awaited()


def test_auth_failed_reflects_a_rejected_password():
    hub = ThermexHub(MagicMock(), "192.168.1.100", "pw", "entry")
    assert hub.auth_failed is False

    hub._auth_failed = True

    assert hub.auth_failed is True
