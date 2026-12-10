STARTUP = """
-------------------------------------------------------------------
Thermex Hood API integration

Version: %s
This is a custom integration
If you have any issues with this you need to open an issue here:
https://github.com/hsk-dk/home-assistant-thermex/issues
-------------------------------------------------------------------
"""
DOMAIN = "thermex_api"
DEFAULT_PORT = 9999
WEBSOCKET_PATH = "/api"
# Signal for dispatching notify messages
THERMEX_NOTIFY = "thermex_api_notify"
STORAGE_VERSION = 1
RUNTIME_STORAGE_FILE = f"{DOMAIN}_{{entry_id}}_runtime.json"

# Connection and Watchdog settings
DEFAULT_HEARTBEAT_INTERVAL = 30  # Seconds between heartbeat status requests
DEFAULT_CONNECTION_TIMEOUT = 120  # Seconds before connection considered dead
DEFAULT_RECONNECT_DELAY = 2  # Seconds between reconnection attempts
RECONNECT_WAIT_TIMEOUT = 10  # Seconds to wait for a reconnection another task started
MAX_RECONNECT_ATTEMPTS = 3  # Maximum number of consecutive reconnection attempts
MIN_CONNECTION_LIFETIME = 5  # A connection closed sooner than this (s) is reopened after a pause
MIN_CONNECTION_LIFETIME_PAUSE = 5  # Seconds to wait before reopening such a connection
MAX_RECONNECT_PAUSE = 60  # ...which doubles each time it happens again in a row, up to this
QUIET_AFTER_QUICK_CLOSES = 2  # After this many in a row, connection changes are only logged at debug
OFFLINE_ISSUE_DELAY = 3600  # Seconds offline before a repair issue is raised
MAX_MISSED_HEARTBEATS = 2  # Unanswered heartbeats in a row before the connection is dropped
WEBSOCKET_REQUEST_TIMEOUT = 10  # Seconds to wait for websocket response

# Light settings
DEFAULT_BRIGHTNESS = 204  # Default brightness (80% of 255)
MIN_BRIGHTNESS = 0  # Minimum brightness value
MAX_BRIGHTNESS = 255  # Maximum brightness value
FALLBACK_STATUS_TIMEOUT = 15  # Seconds to wait before requesting fallback status

# Runtime tracking settings
RUNTIME_UPDATE_INTERVAL = 30  # Seconds between runtime sensor updates
RUNTIME_CHECKPOINT_INTERVAL = 600  # Seconds between saves of the running session (limits loss on a crash)
DELAYED_TURNOFF_COUNTDOWN_INTERVAL = 60  # Seconds between countdown updates (1 minute)
MAX_ERROR_TEXT = 200  # characters of what the hood sent that are kept in errors
MAX_KEPT_MESSAGE = 2000  # characters of each recent message kept for the diagnostics
MAX_MESSAGE_SIZE = 64 * 1024  # bytes; the hood's messages are a few hundred
RUNTIME_SAVE_DELAY = 10  # seconds; changes the hood reports are written together
DELAYED_OFF_CATCH_UP_MINUTES = 15  # a missed turn-off is still carried out this long after it was due
DELAYED_OFF_RETRY_SECONDS = 30  # pause between those attempts
DEFAULT_ALERT_HOURS = 30  # Filter cleaning notice after this many runtime hours
DEFAULT_ALERT_DAYS = 90  # ...or this many days since the last reset
MIN_DELAYED_OFF_MINUTES = 1
MAX_DELAYED_OFF_MINUTES = 120
DEFAULT_DELAYED_OFF_MINUTES = 10
MINIMUM_RUNTIME_FOR_NO_RESET_ALERT = 5  # Minimum runtime hours to trigger alert when no reset date exists