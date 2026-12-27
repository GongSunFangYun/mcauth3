# mcauth3 - Minecraft Microsoft Authentication

[![GitHub release](https://img.shields.io/github/v/release/GongSunFangYun/mcauth3?style=flat-square)]()
[![Downloads](https://img.shields.io/github/downloads/GongSunFangYun/mcauth3/total?style=flat-square)]()
[![Stars](https://img.shields.io/github/stars/GongSunFangYun/mcauth3?style=flat-square)]()
[![Forks](https://img.shields.io/github/forks/GongSunFangYun/mcauth3?style=flat-square)]()
[![Issues](https://img.shields.io/github/issues/GongSunFangYun/mcauth3?style=flat-square)]()
[![License](https://img.shields.io/github/license/GongSunFangYun/mcauth3?style=flat-square)]()

A minimalist **async** Python library for Minecraft Microsoft account authentication.

## Features

### 1. Pure Async HTTP
`AsyncMCMSA` is built directly on `httpx.AsyncClient` for true non-blocking network I/O — no blocking `requests` wrapped in threads, and no fake async shims. HTTP runs natively via `httpx`, with lightweight `typing_extensions` used for PEP 702 deprecation markers.

### 2. Clean Async API, Drop-in 1.1.0 Migration Path
New code uses the async coroutines on `AsyncMCMSA`:
- `await auth.start_auth()` — Start the authentication process (get a device code)
- `await auth.finish_auth(device_info)` — Complete the authentication process (non-blocking poll loop)
- `await auth.refresh_auth(refresh_token)` — Refresh an existing session without user interaction

Existing **1.1.0** code using synchronous `MCMSA()` keeps working with **zero code changes** (`auth.start_auth()`, `auth.finish_auth(...)`, etc.), while emitting a runtime `DeprecationWarning` recommending the async `AsyncMCMSA` API.

### 3. Full OAuth2 Device Flow Support
Implements Microsoft's OAuth2 device code flow with `authorization_pending`, `slow_down`, timeout, denial, and cancellation handling — ideal for GUI launchers and async services.

### 4. Complete Minecraft Integration
Handles the entire chain: Microsoft → Xbox Live → XSTS → Minecraft Services → Player Profile.

## Installation

```bash
pip install mcauth3
```

## Using Your Own Azure App ID

By default `AsyncMCMSA()` (and legacy `MCMSA()`) uses mcauth3's built-in client ID. To run under your own Azure application:

1. Register an application in the [Azure portal](https://portal.azure.com) → **App registrations**
2. Under **Authentication**, enable **"Allow public client flows"**
3. Pass the **Application (client) ID**:

```python
from mcauth3 import AsyncMCMSA

auth = AsyncMCMSA(client_id="your-azure-application-id")
```

## Quick Start (New Async API)

```python
import asyncio
from mcauth3 import AsyncMCMSA

async def main():
    async with AsyncMCMSA() as auth:
        # 1. Get device code
        device_info = await auth.start_auth()
        print(f"Visit: {device_info['verification_uri']}")
        print(f"Code: {device_info['user_code']}")

        # 2. Poll non-blockingly until the user verifies
        result = await auth.finish_auth(device_info)

        print(f"Player: {result['profile']['name']}")
        print(f"Access Token: {result['tokens']['minecraft_access_token']}")

        # Save this and save the new one again after every refresh (rotation)
        return result['tokens']['microsoft_refresh_token']

refresh_token = asyncio.run(main())
```

## Migrating from 1.1.0 (Synchronous `MCMSA`)

The 1.1.0 class name and method signatures are unchanged on `MCMSA`:

```python
from mcauth3 import MCMSA

auth = MCMSA()  # or MCMSA(client_id="...") — works exactly like 1.1.0
device_data = auth.start_auth()        # returns dict directly; emits DeprecationWarning
result = auth.finish_auth(device_data) # returns dict directly; emits one DeprecationWarning for finish_auth
```

- All 8 original public methods (`start_auth`, `poll_microsoft_token`, `finish_auth`, `refresh_auth`, `auth_xbox_live`, `auth_xsts`, `login_minecraft`, `get_minecraft_pf`) are decorated with `@deprecated` (`typing.deprecated` where available, otherwise `typing_extensions.deprecated`).
- Each direct call emits a `DeprecationWarning` telling you which `AsyncMCMSA` method to switch to. Internal delegation does **not** stack extra warnings — calling `finish_auth()` warns once for `finish_auth`.
- Note: by default Python prints each distinct warning once per call site and suppresses repeats (run with `python -W always` or `pytest` to see every emission). Warnings are not raised as exceptions unless you configure `warnings.simplefilter("error")`.
- Synchronous `MCMSA` uses a native blocking `httpx.Client` (not threads wrapping async code) and supports `with MCMSA() as auth:` / `auth.close()`.
- `MCMSA` sync methods will be removed in a future release; `AsyncMCMSA` methods are **not** marked deprecated.

## Async API Reference

### `AsyncMCMSA` Class

All methods are native `async def` coroutines and must be `await`ed.

#### Constructor
```python
AsyncMCMSA(client_id=None, client=None, timeout=30)
```
- **`client_id`** (str, optional): Your Azure application (client) ID. Defaults to mcauth3's built-in public client ID.
- **`client`** (`httpx.AsyncClient`, optional): Reuse your own HTTP client (for proxies, custom transports, TLS settings, etc.). If passed, **you** close it; otherwise `AsyncMCMSA` creates and owns one.
- **`timeout`** (float or `httpx.Timeout`, optional): Per-request timeout in seconds (default `30`). Adjustable via `auth.timeout`.

**Lifecycle**: Use `async with AsyncMCMSA() as auth:` or `await auth.close()`. Await calls **sequentially** on one instance (use separate instances for parallel accounts). Legacy `MCMSA(client_id=None, client=None, timeout=30)` accepts the same constructor arguments (with an `httpx.Client` for `client`).

### Core Coroutines

#### `await start_auth()`
Requests a device code from Microsoft.

Returns:
```json
{
    "user_code": "ABCDEFGH",
    "device_code": "device_code_string",
    "verification_uri": "https://www.microsoft.com/link",
    "expires_in": 900,
    "interval": 5,
    "message": "To sign in..."
}
```

#### `await finish_auth(device_code_data, cancel_event=None)`
Polls Microsoft (non-blockingly) until the user approves, then runs Xbox Live → XSTS → Minecraft → Profile. Raises `OAuthError` immediately on denial/expiry, `AuthTimeoutError` when the device code lifetime is exhausted, and `AuthCancelledError` if `cancel_event` is set.

**Parameters**:
- `device_code_data` (dict): The dictionary returned by `start_auth()`.
- `cancel_event` (optional): Any object with an `.is_set()` method (such as `threading.Event`).

Returns:
```json
{
    "tokens": {
        "microsoft_access_token": "eyJ...",
        "microsoft_refresh_token": "0.A...",
        "xbl_token": "eyJ...",
        "xsts_token": "eyJ...",
        "minecraft_access_token": "eyJ...",
        "expires_in": 86400
    },
    "profile": {
        "id": "1234567890abcdef1234567890abcdef",
        "name": "PlayerName",
        "skins": [
            {
                "id": "skin-id",
                "state": "ACTIVE",
                "url": "https://...",
                "variant": "CLASSIC"
            }
        ],
        "capes": [
            {
                "id": "cape-id",
                "state": "ACTIVE",
                "url": "https://...",
                "alias": "MIGRATOR"
            }
        ]
    }
}
```

#### `await refresh_auth(refresh_token)`
Exchanges a stored Microsoft refresh token for a fresh access token and re-runs the full Xbox → Minecraft chain without user interaction.

**Note**: Microsoft rotates refresh tokens — always store the new `result['tokens']['microsoft_refresh_token']` after each refresh. If Microsoft omits a new refresh token, the previous one is kept. An expired or revoked refresh token raises `OAuthError` (fall back to `start_auth()` / `finish_auth()`).

The lower-level building blocks (`poll_microsoft_token`, `auth_xbox_live`, `auth_xsts`, `login_minecraft`, `get_minecraft_pf`) are also async coroutines on `AsyncMCMSA`.

## Long-Term Authentication (Refresh Tokens)

```python
import asyncio
import json
import os
from mcauth3 import AsyncMCMSA, OAuthError

TOKEN_FILE = "auth_tokens.json"

def load_refresh_token():
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE) as f:
            return json.load(f).get("refresh_token")
    return None

def save_refresh_token(token):
    with open(TOKEN_FILE, "w") as f:
        json.dump({"refresh_token": token}, f)

async def get_session():
    async with AsyncMCMSA() as auth:
        token = load_refresh_token()
        if token:
            try:
                result = await auth.refresh_auth(token)
                save_refresh_token(result["tokens"]["microsoft_refresh_token"])
                return result
            except OAuthError:
                pass  # revoked or expired -> full device flow below

        device = await auth.start_auth()
        print(f"Visit {device['verification_uri']} and enter {device['user_code']}")
        result = await auth.finish_auth(device)
        save_refresh_token(result["tokens"]["microsoft_refresh_token"])
        return result

result = asyncio.run(get_session())
print(f"Signed in as {result['profile']['name']}")
```

## Cancelling an Async Authentication

1. **Cancelling the asyncio task** (`task.cancel()` or cancelling a `run_coroutine_threadsafe` future): immediately interrupts the current HTTP or sleep `await` and raises `asyncio.CancelledError`, also aborting the underlying HTTP request.
2. **Setting `cancel_event`** (`threading.Event`) passed to `AsyncMCMSA.finish_auth(device, cancel_event=ev)` or `poll_microsoft_token(device, cancel_event=ev)`: raises `AuthCancelledError` (subclass of `MCAuthError`) during polling. Useful when a cancel button lives in a non-async UI thread.

## GUI Launcher Integration (Non-Blocking UI)

`mcauth3` has no GUI framework dependency. If your GUI drives an asyncio loop (e.g. Qt with `qasync`), create a task directly:

```python
import asyncio
from mcauth3 import AsyncMCMSA

login_task = None

async def do_login():
    async with AsyncMCMSA() as auth:
        device = await auth.start_auth()
        return await auth.finish_auth(device)

def on_login_clicked():
    global login_task
    login_task = asyncio.create_task(do_login())

def on_cancel_clicked():
    if login_task and not login_task.done():
        login_task.cancel()
```

For any GUI toolkit (Tkinter, PyQt/PySide without qasync, wxPython), run one asyncio loop on a background daemon thread and submit coroutines with `asyncio.run_coroutine_threadsafe` — the UI thread never blocks:

```python
import asyncio
import threading
from mcauth3 import AsyncMCMSA

ui_loop = asyncio.new_event_loop()

def _run_loop():
    asyncio.set_event_loop(ui_loop)
    ui_loop.run_forever()

threading.Thread(target=_run_loop, daemon=True).start()

async def do_login():
    async with AsyncMCMSA() as auth:
        device = await auth.start_auth()
        # dispatch UI update back to the GUI thread here (root.after / Qt Signal)
        return await auth.finish_auth(device)

future = asyncio.run_coroutine_threadsafe(do_login(), ui_loop)
# on Cancel button: future.cancel()  -> cancels the coroutine immediately
```

## Web / Service Integration (FastAPI Example)

```python
from fastapi import FastAPI, HTTPException
from mcauth3 import AsyncMCMSA, OAuthError

app = FastAPI()

@app.post("/auth/refresh")
async def refresh(refresh_token: str):
    try:
        async with AsyncMCMSA() as auth:
            return await auth.refresh_auth(refresh_token)
    except OAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
```

## Error Handling

All library-raised errors derive from `mcauth3.MCAuthError`:

- **`MCAuthError`** — base class for all library-specific errors (also raised directly when the account has no Minecraft profile, HTTP 404)
- **`OAuthError`** — the OAuth token endpoint rejected the request (user denied, code expired, invalid/expired refresh token, ...)
- **`AuthTimeoutError`** — the user did not finish verification within the device-code lifetime
- **`XboxAuthError`** — the Xbox Live / XSTS chain failed (no Xbox profile, banned account, underage account, ...)
- **`AuthCancelledError`** — cancelled via `cancel_event` (task cancellation raises `asyncio.CancelledError` instead)

Errors from `httpx` are deliberately **not** subclasses of `MCAuthError`:
- **`httpx.RequestError`** (such as `httpx.ConnectError` or `httpx.ReadTimeout`) for network/connection failures. Device-code polling tolerates transient `httpx.RequestError`s until the budget runs out; they propagate immediately in the Xbox/Minecraft steps.
- **`httpx.HTTPStatusError`** (from `raise_for_status()`) on unexpected HTTP rejections in `start_auth()`, `login_minecraft()`, and `get_minecraft_pf()` (both subclass `httpx.HTTPError`).

```python
import asyncio
import httpx
from mcauth3 import AsyncMCMSA, OAuthError, AuthTimeoutError, XboxAuthError, MCAuthError

async def safe_login():
    try:
        async with AsyncMCMSA() as auth:
            device = await auth.start_auth()
            return await auth.finish_auth(device)
    except AuthTimeoutError as e:
        print(f"User did not verify in time: {e}")
    except OAuthError as e:
        print(f"User denied or code expired: {e}")
    except XboxAuthError as e:
        print(f"Xbox issue: {e}")
    except MCAuthError as e:
        print(f"Library error (e.g. no Minecraft profile): {e}")
    except httpx.HTTPError as e:
        print(f"HTTP / network error: {e}")

asyncio.run(safe_login())
```

## Requirements

- Python 3.10+
- httpx~=0.29.0
- typing_extensions>=4.12

## License

MIT License

## Source Code

Available at: https://github.com/GongSunFangYun/mcauth3
