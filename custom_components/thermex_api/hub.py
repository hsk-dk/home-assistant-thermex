import asyncio
import collections
import json
import logging
from collections.abc import Callable, Mapping
from typing import Any

import aiohttp
from aiohttp import ClientWebSocketResponse, WSMsgType
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    DEFAULT_CONNECTION_TIMEOUT,
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_RECONNECT_DELAY,
    DOMAIN,
    MAX_ERROR_TEXT,
    MAX_KEPT_MESSAGE,
    MAX_MESSAGE_SIZE,
    MAX_MISSED_HEARTBEATS,
    MAX_RECONNECT_ATTEMPTS,
    MAX_RECONNECT_PAUSE,
    MIN_CONNECTION_LIFETIME,
    MIN_CONNECTION_LIFETIME_PAUSE,
    QUIET_AFTER_QUICK_CLOSES,
    RECONNECT_WAIT_TIMEOUT,
    THERMEX_NOTIFY,
    WEBSOCKET_PATH,
    WEBSOCKET_REQUEST_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)

_REQUEST_MAP: dict[str, str] = {
    "authenticate":    "Authenticate",
    "update":          "Update",
    "status":          "Status",
    "protocolversion": "ProtocolVersion",
}

class ThermexAuthError(ConnectionError):
    """The hood rejected the API password."""


class _ConnectionLost(Exception):
    """Raised into a waiting request when the socket it was sent on has closed."""


class ThermexRequestError(HomeAssistantError):
    """The hood answered an Update with an error status."""


class ThermexHub:
    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        api_key: str,
        entry_id: str,
        device_id: str | None = None,
    ):
        self._hass = hass
        self._entry_id = entry_id 
        self._host = host
        self._api_key = api_key
        # Stable id used for the device and entity unique ids. It must not depend
        # on the IP address (which can change); the config entry stores it.
        self.unique_id = device_id or f"thermex_{host.replace('.', '_')}"
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        # Responses are matched by name only, so allow one in-flight request per type
        self._request_locks: dict[str, asyncio.Lock] = {}
        self._ws_lock = asyncio.Lock()
        self._ws: ClientWebSocketResponse | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._session: aiohttp.ClientSession | None = None  # HA's shared session; never closed here
        self._auth_failed = False
        # Set by the integration: called once when the hood rejects the password
        self.on_auth_failure: Callable[[], None] | None = None
        self._protocol_version: str | None = None
        self.mac: str | None = None  # known once the hood has announced itself (DHCP)

        self._connection_state: str = "disconnected"
        self.last_status: dict[str, Any] | None = None
        self.state_fresh = False  # a full Status has arrived on the current connection
        self.last_error: str | None = None
        self.recent_messages: collections.deque[Any] = collections.deque(maxlen=10)
        self._connected_at = 0.0
        self._quick_closes = 0  # connections in a row that the hood closed right after opening
        self._paused_until = 0.0  # loop time before which the watchdog leaves a closed socket

        self._reconnect_lock = asyncio.Lock()
        self._reconnect_delay = DEFAULT_RECONNECT_DELAY
        self._reconnect_event = asyncio.Event()  # Signal when reconnection completes
        self._closing = False  # Flag to prevent operations during close
        self._silent = False  # closing because Home Assistant stops: entities are left as they are
        
        # Watchdog settings
        self._watchdog_task: asyncio.Task[None] | None = None
        self._last_activity = 0.0  # Will be set properly when loop starts
        self._heartbeat_interval = DEFAULT_HEARTBEAT_INTERVAL
        self._missed_heartbeats = 0  # Heartbeats in a row the hood did not answer
        self._heartbeat_lock = asyncio.Lock()  # Prevent concurrent heartbeats
        self._last_heartbeat = 0.0  # Track last heartbeat time
        self._connection_timeout = DEFAULT_CONNECTION_TIMEOUT
        self._reconnect_wait: float = RECONNECT_WAIT_TIMEOUT

    @property
    def signal(self) -> str:
        """Dispatcher signal for the hood's Status and Notify data (scoped per config entry)."""
        return f"{THERMEX_NOTIFY}_{self._entry_id}"

    @property
    def availability_signal(self) -> str:
        """Dispatcher signal sent whenever the connection state changes."""
        return f"{THERMEX_NOTIFY}_availability_{self._entry_id}"

    @property
    def available(self) -> bool:
        """Whether we are connected and authenticated."""
        return self._connection_state == "connected"

    @property
    def auth_failed(self) -> bool:
        """Whether the hood rejected the API password (reauthentication is needed)."""
        return self._auth_failed

    def _set_connection_state(self, state: str) -> None:
        """Change the connection state; log loss/recovery once and tell the entities."""
        was_available = self.available
        previous = self._connection_state
        self._connection_state = state
        if was_available != self.available and not self._closing:
            # A hood that keeps closing the connection would fill the log with the same two
            # lines every few seconds: say it once (see the receive loop), then only debug
            quiet = self._quick_closes > QUIET_AFTER_QUICK_CLOSES
            if self.available:
                _LOGGER.log(
                    logging.DEBUG if quiet else logging.INFO,
                    "Connection to Thermex hood %s restored", self._host,
                )
            else:
                _LOGGER.log(
                    logging.DEBUG if quiet else logging.WARNING,
                    "Connection to Thermex hood %s lost: %s", self._host, self.last_error or state,
                )
        if state != previous and not self._silent:
            async_dispatcher_send(self._hass, self.availability_signal)

    async def _ensure_connected(self) -> None:
        """Ensure that the WebSocket connection is alive, reconnect if needed."""
        if self._closing:
            raise ConnectionError("Hub is closing")
        if self._auth_failed:
            raise ThermexAuthError("API password was rejected; reauthentication required")
        
        if self._ws and not self._ws.closed:
            return
        
        # Try to acquire reconnection responsibility
        if self._reconnect_lock.locked():
            # Another task is reconnecting, wait for it
            await self._wait_for_reconnection()
            return
        
        async with self._reconnect_lock:
            # Double-check after acquiring lock
            if self._closing:
                raise ConnectionError("Hub is closing")
            
            if self._ws and not self._ws.closed:
                return  # Another task reconnected while we waited
            
            try:
                await self._perform_reconnection()
            finally:
                # Signal all waiting tasks that reconnection attempt completed
                self._reconnect_event.set()
                # Reset for next reconnection
                self._reconnect_event.clear()
    
    async def _wait_for_reconnection(self) -> None:
        """Wait for another task to complete reconnection."""
        _LOGGER.debug("Reconnection in progress, waiting...")
        try:
            await asyncio.wait_for(self._reconnect_event.wait(), timeout=self._reconnect_wait)
            if self._ws and not self._ws.closed:
                _LOGGER.debug("Connection restored by another task")
                return
            # Reconnection completed but connection still dead
            raise ConnectionError("Reconnection completed but connection failed")
        except TimeoutError:
            raise ConnectionError(f"Reconnection timeout - waited {self._reconnect_wait:g} seconds")
    
    async def _perform_reconnection(self) -> None:
        """Perform the actual reconnection with retries."""
        await self._close_connection()
        
        _LOGGER.debug("ThermexHub: WebSocket disconnected, attempting to reconnect...")
        for attempt in range(1, MAX_RECONNECT_ATTEMPTS + 1):
            if self._closing:
                raise ConnectionError("Hub closing during reconnection")
            
            try:
                await self.connect()
                _LOGGER.debug("ThermexHub: WebSocket reconnected successfully")
                return
            except ThermexAuthError:
                self._auth_failed = True
                self.last_error = "Authentication failed: API password was rejected"
                _LOGGER.error("ThermexHub: API password rejected, giving up reconnecting")
                if self.on_auth_failure:
                    self.on_auth_failure()
                raise
            except Exception as err:
                self.last_error = f"Reconnect attempt {attempt} failed: {err}"
                _LOGGER.debug("ThermexHub: Reconnect attempt %d/%d failed: %s", 
                            attempt, MAX_RECONNECT_ATTEMPTS, err)
                if attempt < MAX_RECONNECT_ATTEMPTS:
                    await asyncio.sleep(self._reconnect_delay)
        
        raise ConnectionError(f"Failed to reconnect after {MAX_RECONNECT_ATTEMPTS} attempts")

    async def _close_connection(self) -> None:
        """Close WebSocket and session without affecting tasks."""
        ws = self._ws
        if ws:
            try:
                await ws.close()
            except Exception as e:
                _LOGGER.debug("Error closing WebSocket: %s", e)
            # A silent peer makes the close take a while, and the receive loop may have
            # reconnected meanwhile: leave the new socket alone
            if self._ws is not ws:
                return
            self._ws = None
            
        # The aiohttp session is Home Assistant's shared one: just drop our reference
        self._session = None

    async def connect(self) -> None:
        """Connect and authenticate; leaves no open resources on failure."""
        try:
            await self._connect()
        except BaseException:
            await self._close_connection()
            raise

    async def _cancel_recv_task(self) -> None:
        """Cancel a previous receive loop so reconnects never leave two running."""
        task = self._recv_task
        self._recv_task = None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _open_authenticated(self) -> ClientWebSocketResponse:
        """Open a socket and log in on it; nobody else sees the socket before that.

        Requests from other tasks are only sent once `self._ws` is set, so they can
        never end up on a socket that has not authenticated yet (whose next message
        would be taken for the answer to the login).
        """
        try:
            self._session = async_get_clientsession(self._hass)
            url = f"ws://{self._host}:{DEFAULT_PORT}{WEBSOCKET_PATH}"
            _LOGGER.debug("Connecting to Thermex at %s", url)
            # A hood that only half answers must not block setup or the config flow
            async with asyncio.timeout(WEBSOCKET_REQUEST_TIMEOUT):
                ws = await self._session.ws_connect(url, max_msg_size=MAX_MESSAGE_SIZE)
        except Exception as err:
            self.last_error = str(err) or type(err).__name__
            self._set_connection_state("error")
            raise

        try:
            await self._authenticate(ws)
        except BaseException:
            try:
                await ws.close()
            except Exception as err:
                _LOGGER.debug("Error closing WebSocket: %s", err)
            raise
        return ws

    async def _authenticate(self, ws: ClientWebSocketResponse) -> None:
        """Send the API password and check the hood's answer."""
        auth_payload = {"Request": "Authenticate", "Data": {"Code": self._api_key}}
        try:
            async with asyncio.timeout(WEBSOCKET_REQUEST_TIMEOUT):
                await ws.send_json(auth_payload)
                msg = await ws.receive()
        except Exception as err:
            reason = str(err) or type(err).__name__
            self._set_connection_state("error")
            self.last_error = f"Authentication send/receive failed: {reason}"
            raise ConnectionError(f"Authentication send/receive failed: {reason}") from err

        if msg.type != WSMsgType.TEXT:
            self._set_connection_state("error")
            self.last_error = "Authentication failed: no text response"
            raise ConnectionError("Authentication failed: no text response")
        try:
            data = json.loads(msg.data)
        except ValueError as err:
            self._set_connection_state("error")
            self.last_error = "Authentication failed: the answer was not JSON"
            raise ConnectionError("Authentication failed: the answer was not JSON") from err
        if not isinstance(data, dict):
            self._set_connection_state("error")
            self.last_error = "Authentication failed: unexpected answer"
            raise ConnectionError("Authentication failed: unexpected answer")
        if data.get("Response") != "Authenticate" or data.get("Status") != 200:
            _LOGGER.debug("Authentication rejected: %s", data)
            self._set_connection_state("error")
            # Cut what the hood sent: it ends up in the diagnostics and in errors
            shown = str(data)[:MAX_ERROR_TEXT]
            self.last_error = f"Authentication failed: {shown}"
            # Only 401 (unauthorized) means the password is wrong; 400/500 are
            # protocol or device errors and must not start a reauth prompt.
            if data.get("Response") == "Authenticate" and data.get("Status") == 401:
                raise ThermexAuthError(f"Authentication failed: {shown}")
            raise ConnectionError(f"Authentication failed: {shown}")
        _LOGGER.debug("Authenticated successfully with Thermex (status=200)")

    async def _connect(self) -> None:
        # Initialize activity timer and reset startup flag
        self._last_activity = asyncio.get_event_loop().time()
        await self._cancel_recv_task()

        ws = await self._open_authenticated()
        if self._closing:
            # The hub was closed while we were connecting: leave nothing behind
            await ws.close()
            raise ConnectionError("Hub is closing")
        self._ws = ws
        self.state_fresh = False
        self._connected_at = asyncio.get_event_loop().time()
        self._set_connection_state("connected")

        self._recv_task = self._hass.async_create_background_task(
            self._recv_loop(), f"{DOMAIN}_recv_{self._entry_id}"
        )
        # Reconnects call connect() again (even from the watchdog itself): keep one watchdog
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = self._hass.async_create_background_task(
                self._watchdog_loop(), f"{DOMAIN}_watchdog_{self._entry_id}"
            )

        try:
            # Without the resend: this runs while reconnecting, and a resend would
            # wait for that very reconnection to finish
            proto_resp = await self.send_request("protocolversion", {}, resend_if_lost=False)
            if proto_resp.get("Status") == 200:
                data = proto_resp.get("Data", {})
                # Handle both formats: {"Version": "1.1"} or {"MajorVersion": 1, "MinorVersion": 1}
                if "Version" in data:
                    self._protocol_version = str(data["Version"])[:MAX_ERROR_TEXT]
                elif "MajorVersion" in data and "MinorVersion" in data:
                    major = data["MajorVersion"]
                    minor = data["MinorVersion"]
                    self._protocol_version = f"{major}.{minor}"[:MAX_ERROR_TEXT]
                else:
                    self._protocol_version = "unknown"
                _LOGGER.debug("ProtocolVersion response data: %s", data)
                _LOGGER.debug("Parsed protocol version: %s", self._protocol_version)
            else:
                _LOGGER.error(
                    "ProtocolVersion returned non-200 status: %s",
                    str(proto_resp)[:MAX_ERROR_TEXT],
                )
        except TimeoutError:
            _LOGGER.debug("No ProtocolVersion response within timeout, skipping negotiation")
        except ConnectionError as err:
            # The "connection lost" message already says why
            _LOGGER.debug("ProtocolVersion request failed: %s", err)
        except Exception as err:
            reason = str(err)[:MAX_ERROR_TEXT]
            _LOGGER.error("ProtocolVersion request failed: %s", reason)
            self.last_error = f"ProtocolVersion request failed: {reason}"
        await asyncio.sleep(0.1)
        if ws.closed:
            return  # the receive loop reconnects, after a pause if it was closed at once
        self._hass.async_create_background_task(
            self._request_initial_status(), f"{DOMAIN}_initial_status_{self._entry_id}"
        )

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        ws = self._ws
        errored = False
        try:
            async for msg in ws:
                # Update activity timestamp whenever we receive a message
                self._last_activity = asyncio.get_event_loop().time()

                self.recent_messages.append(str(getattr(msg, "data", msg))[:MAX_KEPT_MESSAGE])
                if msg.type == WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                        if not isinstance(payload, dict):
                            continue

                        if "Response" in payload:
                            key = payload["Response"].lower()
                            fut = self._pending.pop(key, None)
                            if fut and not fut.done():
                                fut.set_result(payload)

                            if payload["Response"] in ("Status", "Update") and payload.get("Status") == 401:
                                # The hood no longer counts us as logged in: only a new
                                # connection logs in again (and asks for a new password
                                # if that is what changed)
                                self.last_error = "The hood no longer accepts the login (status 401)"
                                errored = True
                                await ws.close()
                                break

                            if payload["Response"] == "Status":
                                self.last_status = payload
                                data = payload.get("Data", {}) or {}
                                if isinstance(data, Mapping):
                                    _LOGGER.debug("Status update dispatch: %s", data)
                                    if data:
                                        self.state_fresh = True
                                    async_dispatcher_send(self._hass, self.signal, data)

                        elif "Notify" in payload:
                            ntf = payload["Notify"]
                            data = payload.get("Data", {}) or {}
                            if isinstance(data, Mapping):
                                _LOGGER.debug("Received Notify '%s': %s", ntf, data)
                                async_dispatcher_send(self._hass, self.signal, data)

                    except Exception as err:
                        self.last_error = f"Error parsing message: {str(err)[:MAX_ERROR_TEXT]}"

                elif msg.type == WSMsgType.ERROR:
                    self.last_error = f"WebSocket error: {msg.data}"
                    errored = True
                    _LOGGER.debug("WebSocket error: %s", msg.data)
                    break

        except Exception as err:
            self.last_error = f"Receive loop error: {err}"
        else:
            if not errored and not self._closing:
                # The stream ended: the hood (or the network) closed the connection.
                # Record how, so the "connection lost" warning says why.
                exc = ws.exception()
                self.last_error = (
                    f"Connection closed by the hood (close code {ws.close_code})"
                    + (f": {exc}" if exc else "")
                )
        finally:
            current = ws is self._ws and not self._closing
            if current:
                lived = asyncio.get_event_loop().time() - self._connected_at
                self._quick_closes = self._quick_closes + 1 if lived < MIN_CONNECTION_LIFETIME else 0
                if self._quick_closes == QUIET_AFTER_QUICK_CLOSES + 1:
                    _LOGGER.warning(
                        "Thermex hood %s keeps closing the connection right after it opens: "
                        "reconnecting more slowly, and logging only at debug level until it holds",
                        self._host,
                    )
            self._set_connection_state("disconnected")
            # Reconnect right away instead of waiting for the next watchdog tick,
            # unless we are shutting down or a reconnect already replaced this socket.
            if current:
                # Requests sent on this socket will never be answered: release them now so
                # they are re-sent on the new connection instead of waiting out the timeout.
                self._release_pending()
                # A connection that was closed right after it opened is reopened after
                # a pause that doubles each time in a row, so a misbehaving hood is not hammered.
                pause = self._reconnect_pause()
                self._paused_until = asyncio.get_event_loop().time() + pause
                self._hass.async_create_background_task(
                    self._reconnect_now(pause), f"{DOMAIN}_reconnect_{self._entry_id}"
                )

    def _reconnect_pause(self) -> float:
        """Seconds to wait before reopening a connection: none after a good one."""
        if not self._quick_closes:
            return 0.0
        return min(
            float(MAX_RECONNECT_PAUSE),
            float(MIN_CONNECTION_LIFETIME_PAUSE * 2 ** (self._quick_closes - 1)),
        )

    def _release_pending(self) -> None:
        """Wake every request that is waiting on the connection that just closed."""
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(_ConnectionLost())

    async def _reconnect_now(self, pause: float = 0.0) -> None:
        """Reconnect (almost) immediately after the connection was closed."""
        try:
            if pause:
                await asyncio.sleep(pause)
            await self._ensure_connected()
        except Exception as err:
            _LOGGER.debug("Immediate reconnect failed, the watchdog will retry: %s", err)

    async def _reconnect_dead_connection(self, reason: str) -> None:
        """The socket looks open but the hood is gone (power cut, network): start over.

        A dead peer sends no close frame, so the socket stays "open" and the entities would
        keep showing the last state. Mark the hood unavailable, drop the socket and reconnect.
        """
        self._missed_heartbeats = 0
        self.last_error = reason
        # A connection that had held ends any quiet spell: this loss is worth a warning
        if asyncio.get_event_loop().time() - self._connected_at >= MIN_CONNECTION_LIFETIME:
            self._quick_closes = 0
        self._set_connection_state("disconnected")
        try:
            await self._close_connection()
            await self._ensure_connected()
        except Exception as err:
            _LOGGER.debug("ThermexHub: Reconnecting a dead connection failed: %s", err)

    async def _watchdog_loop(self) -> None:
        """Watchdog loop that monitors connection health and sends periodic heartbeats."""
        _LOGGER.debug("ThermexHub: Watchdog loop started")
        
        while not self._closing:
            try:
                await asyncio.sleep(self._heartbeat_interval)
                
                # Skip if we're closing or reconnecting
                if self._closing or self._reconnect_lock.locked():
                    continue
                
                # Check if connection is still alive
                if not self._ws or self._ws.closed:
                    if asyncio.get_event_loop().time() < self._paused_until:
                        continue  # the paced reconnect is on its way
                    _LOGGER.debug("ThermexHub: Watchdog detected closed WebSocket")
                    try:
                        await self._ensure_connected()
                    except Exception as e:
                        _LOGGER.debug("ThermexHub: Watchdog reconnection failed: %s", e)
                    continue
                
                current_time = asyncio.get_event_loop().time()
                time_since_activity = current_time - self._last_activity
                
                # If no activity for too long, consider connection dead
                if time_since_activity > self._connection_timeout:
                    _LOGGER.warning(
                        "ThermexHub: No activity for %.1f seconds, reconnecting...", 
                        time_since_activity
                    )
                    await self._reconnect_dead_connection(
                        f"No activity from the hood for {time_since_activity:.0f} seconds"
                    )
                    continue

                # Send heartbeat (status request) to keep connection alive - but only if not already in progress
                async with self._heartbeat_lock:
                    current_time = asyncio.get_event_loop().time()
                    # Only send heartbeat if enough time has passed since last one
                    if current_time - self._last_heartbeat > self._heartbeat_interval / 2:
                        try:
                            _LOGGER.debug("ThermexHub: Sending heartbeat status request")
                            await self.send_request("status", {})
                            _LOGGER.debug("ThermexHub: Heartbeat successful")
                            self._last_heartbeat = current_time
                            self._missed_heartbeats = 0
                        except ConnectionError as err:
                            _LOGGER.debug("ThermexHub: Heartbeat failed due to connection: %s", err)
                            # Don't immediately reconnect on connection errors - let the next iteration handle it
                        except Exception as err:
                            _LOGGER.warning("ThermexHub: Heartbeat failed: %s", err)
                            self._missed_heartbeats += 1
                            if self._missed_heartbeats >= MAX_MISSED_HEARTBEATS:
                                await self._reconnect_dead_connection(
                                    f"The hood did not answer {self._missed_heartbeats} heartbeats in a row"
                                )

            except asyncio.CancelledError:
                _LOGGER.debug("ThermexHub: Watchdog loop cancelled")
                break
            except Exception as err:
                _LOGGER.error("ThermexHub: Watchdog loop error: %s", err)
                await asyncio.sleep(5)  # Wait before retrying

    async def send_request(
        self, request: str, body: dict[str, Any], *, resend_if_lost: bool = True
    ) -> dict[str, Any]:
        """Send a request and wait for its matching response.

        Responses carry no request id and are matched by name, so concurrent
        requests of the same type are queued instead of overwriting each other.

        `resend_if_lost=False` is for the requests that belong to one connection: if
        it closes they fail at once instead of opening the next one themselves.
        """
        if self._closing:
            raise ConnectionError("Hub is closing")
        lock = self._request_locks.setdefault(request.lower(), asyncio.Lock())
        await lock.acquire()
        task = asyncio.ensure_future(self._send_request(request, body, resend_if_lost))

        def _finished(done: asyncio.Future[dict[str, Any]]) -> None:
            lock.release()
            if not done.cancelled():
                done.exception()  # mark as seen: the caller may be gone

        task.add_done_callback(_finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Answers are matched by name only. Once sent, the request is seen through,
            # or the next one of its type would be given this one's answer
            if request.lower() not in self._pending:
                task.cancel()
            raise

    async def _send_request(
        self, request: str, body: dict[str, Any], resend_if_lost: bool = True
    ) -> dict[str, Any]:
        """Send a request and wait for its response, with one retry on timeout."""
        if self._closing:
            raise ConnectionError("Hub is closing")

        # Ensure websocket is open (and reconnect if not)
        # If we can't connect, ConnectionError propagates and nothing is sent.
        # A request tied to one connection skips this: it runs while connecting, and
        # reconnecting from there would wait for itself (the check below still applies)
        if resend_if_lost:
            await self._ensure_connected()

        # Prepare future and track it by lowercase key
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        key = request.lower()
        if key in self._pending:
            _LOGGER.warning("Overwriting pending request for key %s", key)
        self._pending[key] = fut

        # Map to actual RPC request name
        req_type = _REQUEST_MAP.get(key, request)
        payload: dict[str, Any] = {"Request": req_type}
        if req_type not in ("Status", "ProtocolVersion"):
            payload["Data"] = body

        # Send the JSON payload once before any waits
        async with self._ws_lock:
            # Double-check connection right before sending
            if self._closing:
                self._pending.pop(key, None)
                raise ConnectionError("Hub is closing")
                
            if self._ws is None or self._ws.closed:
                self._pending.pop(key, None)
                raise ConnectionError("WebSocket connection lost before sending")
            try:
                # Only what the hood sends counts as activity (see _recv_loop): a hood that
                # lost power accepts our heartbeats into the socket buffer but never answers.
                await self._ws.send_json(payload)
                _LOGGER.debug("ThermexHub: Sent %s payload: %s", request, payload)
            except Exception as exc:
                self._pending.pop(key, None)
                raise ConnectionError(f"Failed to send WebSocket message: {exc}")

        async def resend(label: str) -> None:
            """Register a fresh future and send the payload again."""
            nonlocal fut
            if self._closing:
                raise ConnectionError("Hub is closing")
            fut = loop.create_future()
            self._pending[key] = fut
            async with self._ws_lock:
                # Double-check connection before re-sending
                if self._closing:
                    self._pending.pop(key, None)
                    raise ConnectionError("Hub is closing")
                if self._ws is None or self._ws.closed:
                    self._pending.pop(key, None)
                    raise ConnectionError(f"WebSocket connection lost during {label}")
                try:
                    await self._ws.send_json(payload)
                    _LOGGER.debug("ThermexHub: Retrying %s payload: %s", request, payload)
                except Exception as exc:
                    self._pending.pop(key, None)
                    raise ConnectionError(f"Failed to retry WebSocket message: {exc}")

        try:
            # Try up to 2 attempts
            for attempt in (1, 2):
                try:
                    # Wait for matching response
                    return await asyncio.wait_for(fut, timeout=WEBSOCKET_REQUEST_TIMEOUT)
                except _ConnectionLost:
                    # The socket closed under us: do not wait out the timeout, send the
                    # request again as soon as the connection is back.
                    _LOGGER.debug(
                        "ThermexHub: Connection lost while waiting for '%s' (attempt %d/2)",
                        request,
                        attempt,
                    )
                    self._pending.pop(key, None)
                    if attempt == 2 or not resend_if_lost:
                        raise ConnectionError(
                            f"Connection lost while waiting for '{request}'"
                        ) from None
                    await self._ensure_connected()
                    await resend("retry")
                    continue
                except TimeoutError:
                    # Timeout: either retry or give up (don't cascade reconnections)
                    _LOGGER.debug(
                        "ThermexHub: Timeout waiting for '%s' response (attempt %d/2)",
                        request,
                        attempt,
                    )
                    # Clean up old future
                    self._pending.pop(key, None)

                    if attempt == 1:
                        # First timeout → retry: recreate future, re-send
                        await resend("retry")
                        continue

                    # Second timeout → give up (don't trigger cascading reconnections)
                    _LOGGER.warning(
                        "ThermexHub: Second timeout for '%s', giving up", request
                    )
                    raise TimeoutError(f"Request '{request}' timed out after 2 attempts")

            # This should never be reached, but satisfies mypy
            raise RuntimeError(f"Unexpected exit from retry loop for request '{request}'")

        finally:
            # Always remove pending entry (in case of success or error)
            self._pending.pop(key, None)
    async def send_update(self, body: dict[str, Any]) -> dict[str, Any]:
        """Send an Update, require a 200 reply, then read the real state back.

        The hood answers 200 even when it clamped or rewrote a value (e.g.
        brightness 255 becomes 100, 0 turns the light off), so the entities must
        not assume their command was applied as sent. The Status read-back is
        dispatched to the entities by the receive loop.
        """
        try:
            resp = await self.send_request("Update", body)
        except (ConnectionError, TimeoutError) as err:
            raise ThermexRequestError(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"host": self._host},
            ) from err
        status = resp.get("Status")
        if status != 200:
            if status == 400 and await self._fan_update_applied(body):
                _LOGGER.debug(
                    "Update %s answered status %s but the hood applied it", body, status
                )
                return resp
            _LOGGER.debug("Update %s rejected with status %s", body, status)
            raise ThermexRequestError(
                translation_domain=DOMAIN,
                translation_key="request_rejected",
                translation_placeholders={"status": str(status)[:MAX_ERROR_TEXT]},
            )
        try:
            await self.send_request("status", {})
        except Exception as err:
            # Not fatal: the 30 s heartbeat will refresh the state anyway
            _LOGGER.debug("Status read-back after update failed: %s", err)
        return resp

    async def _fan_update_applied(self, body: dict[str, Any]) -> bool:
        """Tell whether a fan Update the hood answered with an error was applied anyway.

        The hood answers status 400 to every Update that turns the fan on or
        changes its speed, but carries the command out. Only the fan is checked
        this way: for anything else an error status is taken at its word.
        """
        fan = body.get("Fan")
        if set(body) != {"Fan"} or not isinstance(fan, dict):
            return False
        try:
            resp = await self.send_request("status", {})
        except Exception as err:
            _LOGGER.debug("Status read-back after a rejected fan update failed: %s", err)
            return False
        state = (resp.get("Data") or {}).get("Fan")
        if not isinstance(state, dict):
            return False
        return all(state.get(key) == value for key, value in fan.items())

    async def _request_initial_status(self) -> None:
        """Ask for the full state right after (re)connecting.

        The receive loop dispatches the answer like any other Status.
        """
        try:
            await self.send_request("status", {}, resend_if_lost=False)
        except ConnectionError as exc:
            # The next connection asks again
            _LOGGER.debug("Initial STATUS request failed: %s", exc)
        except Exception as exc:
            _LOGGER.warning("Initial STATUS request failed: %s", exc)

    @property
    def protocol_version(self) -> str | None:
        """Return the protocol version of the device."""
        return self._protocol_version

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info.

        The hood tells its protocol version, not a firmware version, so none is shown.
        """
        info = DeviceInfo(
            identifiers={(DOMAIN, self.unique_id)},
            manufacturer="Thermex",
            name="Thermex Hood",
            model="ESP-API",
        )
        if self.mac:
            info["connections"] = {(CONNECTION_NETWORK_MAC, self.mac)}
        return info

    @property
    def host(self) -> str:
        """The hood's address."""
        return self._host

    @property
    def connection_state(self) -> str:
        """connected, disconnected, error or closed."""
        return self._connection_state

    def diagnostics(self) -> dict[str, Any]:
        """Connection details for the diagnostics download (never the password)."""
        ws = self._ws
        return {
            "host": self._host,
            "unique_id": self.unique_id,
            "connection_state": self._connection_state,
            "websocket_connected": bool(ws and not ws.closed),
            "pending_requests": list(self._pending),
            "protocol_version": self._protocol_version,
            "last_error": self.last_error,
            "last_status": self.last_status,
            "recent_messages": list(self.recent_messages)[-5:],
        }

    async def close(self, *, silent: bool = False) -> None:
        """Cancel receive loop and close connections.

        `silent` does not tell the entities: while Home Assistant stops, a change to
        "unavailable" would only set off automations.
        """
        self._closing = True
        self._silent = silent
        
        # Cancel pending requests with a clear error
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("Hub is closing"))
        self._pending.clear()
        
        if self._watchdog_task:
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
            self._watchdog_task = None
            
        if self._recv_task:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except asyncio.CancelledError:
                pass
            self._recv_task = None
            
        # Close connection
        await self._close_connection()
        
        self._set_connection_state("closed")
