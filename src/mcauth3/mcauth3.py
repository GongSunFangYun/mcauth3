"""
mcauth3 - Async Minecraft Microsoft Authentication.

Auth chain: Microsoft (device code) -> Xbox Live -> XSTS -> Minecraft services -> profile.
"""

import asyncio
import time
import warnings
import httpx

try:
    from typing import deprecated
except ImportError:
    from typing_extensions import deprecated

# Public OAuth device-code client ID; public clients use no client secret.
CLIENT_ID = "4a07b708-b86d-4365-a55f-f4f23ecb85ab"

SCOPE = "XboxLive.signin offline_access openid profile email"

DEFAULT_TIMEOUT = 30

DEVICE_CODE_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode"
TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
XBL_AUTH_URL = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_AUTH_URL = "https://xsts.auth.xboxlive.com/xsts/authorize"
MC_LOGIN_URL = "https://api.minecraftservices.com/authentication/login_with_xbox"
PROFILE_URL = "https://api.minecraftservices.com/minecraft/profile"

# XSTS signals account-specific failures as HTTP 400 with a numeric XErr body.
XSTS_ERROR_MESSAGES = {
    2148916233: "This Microsoft account has no Xbox Live profile. Sign up at xbox.com and try again.",
    2148916235: "This account is banned from Xbox Live.",
    2148916236: "This account requires adult verification.",
    2148916238: "This account is under 18 and requires parental consent.",
}


class MCAuthError(Exception):
    """Base class for all mcauth3 errors."""


class OAuthError(MCAuthError):
    """Raised when the OAuth token endpoint rejects a request.

    Covers both the device-code flow (user denied, code expired, ...) and
    refresh-token failures (invalid/expired refresh token, ...).
    """


class AuthTimeoutError(MCAuthError):
    """Raised when the user does not finish verification within the device-code lifetime."""


class XboxAuthError(MCAuthError):
    """Raised when the Xbox Live / XSTS authentication chain fails."""


class AuthCancelledError(MCAuthError):
    """Raised when an authentication flow is cancelled via a cancel_event."""


class AsyncMCMSA:
    """Async Minecraft authenticator backed by a native httpx.AsyncClient.

    All HTTP I/O is non-blocking. Cancelling the awaiting task cancels the
    underlying HTTP request and raises asyncio.CancelledError.

    Reuse one instance per flow or account, and await its calls sequentially.
    Pass your own client (an httpx.AsyncClient) to reuse proxies, custom
    transports, or TLS settings; in that case you close it yourself. Otherwise
    use async with or call close() to release the internal client.
    """

    def __init__(self, client_id=None, client=None, timeout=DEFAULT_TIMEOUT):
        self.client_id = client_id or CLIENT_ID
        self.timeout = timeout
        self._owns_client = client is None
        self.client = client if client is not None else httpx.AsyncClient()

    async def close(self):
        if self._owns_client:
            await self.client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    async def _post(self, url, **kwargs):
        return await self.client.post(url, timeout=self.timeout, **kwargs)

    async def _get(self, url, **kwargs):
        return await self.client.get(url, timeout=self.timeout, **kwargs)

    @staticmethod
    def _raise_if_cancelled(cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            raise AuthCancelledError("Authentication cancelled by caller")

    async def _sleep(self, seconds, cancel_event=None):
        if cancel_event is None:
            await asyncio.sleep(seconds)
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            self._raise_if_cancelled(cancel_event)
            left = deadline - loop.time()
            if left <= 0:
                return
            await asyncio.sleep(min(0.2, left))

    async def start_auth(self):
        data = {
            "client_id": self.client_id,
            "scope": SCOPE,
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded"
        }
        response = await self._post(DEVICE_CODE_URL, data=data, headers=headers)
        response.raise_for_status()
        return response.json()

    async def poll_microsoft_token(self, device_code_data, cancel_event=None):
        device_code = device_code_data['device_code']
        poll_interval = max(device_code_data.get('interval', 5), 5)
        # Track remaining seconds so slow_down sleeps count against the expiry budget.
        remaining = int(device_code_data.get('expires_in', 900))

        while remaining > 0:
            self._raise_if_cancelled(cancel_event)
            data = {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": self.client_id,
                "device_code": device_code,
            }
            headers = {
                "Content-Type": "application/x-www-form-urlencoded"
            }

            try:
                response = await self._post(TOKEN_URL, data=data, headers=headers)
            except httpx.RequestError:
                if remaining <= poll_interval:
                    raise
                await self._sleep(poll_interval, cancel_event)
                remaining -= poll_interval
                continue

            if response.status_code == 200:
                return response.json()

            try:
                error_data = response.json()
            except ValueError:
                raise MCAuthError(
                    f"Unexpected token response (HTTP {response.status_code})"
                )

            error = error_data.get('error')
            if error == 'authorization_pending':
                sleep_for = poll_interval
            elif error == 'slow_down':
                poll_interval += 5
                sleep_for = poll_interval
            else:
                message = (
                    error_data.get('error_description') or error
                    or f"Unknown device-code error (HTTP {response.status_code})"
                )
                raise OAuthError(message)

            if remaining <= sleep_for:
                break
            await self._sleep(sleep_for, cancel_event)
            remaining -= sleep_for

        raise AuthTimeoutError(
            "Authentication timeout - the user did not finish verification in time"
        )

    async def finish_auth(self, device_code_data, cancel_event=None):
        token_response = await self.poll_microsoft_token(device_code_data, cancel_event)
        return await self._exchange_microsoft_token(
            token_response['access_token'],
            token_response.get('refresh_token'),
        )

    async def refresh_auth(self, microsoft_refresh_token):
        """Exchange a microsoft_refresh_token from a previous finish_auth or
        refresh_auth call for a fresh session. Returns the same {"tokens",
        "profile"} structure as finish_auth. Microsoft may rotate the refresh
        token; store the returned microsoft_refresh_token again.
        """
        data = {
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": microsoft_refresh_token,
            "scope": SCOPE,
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded"
        }

        response = await self._post(TOKEN_URL, data=data, headers=headers)
        if response.status_code != 200:
            try:
                error_data = response.json()
            except ValueError:
                error_data = {}
            error = error_data.get('error') or f"HTTP {response.status_code}"
            description = (
                error_data.get('error_description')
                or "Failed to refresh the Microsoft token"
            )
            raise OAuthError(f"{error}: {description}")

        token_response = response.json()
        new_refresh_token = token_response.get('refresh_token', microsoft_refresh_token)
        return await self._exchange_microsoft_token(
            token_response['access_token'], new_refresh_token
        )

    async def _exchange_microsoft_token(self, microsoft_access_token, microsoft_refresh_token=None):
        xbl_data = await self.auth_xbox_live(microsoft_access_token)
        xbl_token = xbl_data['Token']
        user_hash = xbl_data['DisplayClaims']['xui'][0]['uhs']

        xsts_data = await self.auth_xsts(xbl_token)
        xsts_token = xsts_data['Token']

        mc_token_data = await self.login_minecraft(user_hash, xsts_token)
        mc_access_token = mc_token_data['access_token']

        profile = await self.get_minecraft_pf(mc_access_token)

        return {
            "tokens": {
                "microsoft_access_token": microsoft_access_token,
                "microsoft_refresh_token": microsoft_refresh_token,
                "xbl_token": xbl_token,
                "xsts_token": xsts_token,
                "minecraft_access_token": mc_access_token,
                "expires_in": mc_token_data['expires_in'],
            },
            "profile": profile,
        }

    async def auth_xbox_live(self, microsoft_access_token):
        # Xbox Live sometimes requires a "d=" prefix; retry only on HTTP rejection, not network errors.
        attempts = [f"d={microsoft_access_token}", microsoft_access_token]
        http_errors = []

        for rps_ticket in attempts:
            request_body = {
                "Properties": {
                    "AuthMethod": "RPS",
                    "SiteName": "user.auth.xboxlive.com",
                    "RpsTicket": rps_ticket,
                },
                "RelyingParty": "http://auth.xboxlive.com",
                "TokenType": "JWT",
            }
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }

            try:
                response = await self._post(XBL_AUTH_URL, json=request_body, headers=headers)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as e:
                http_errors.append(str(e))

        detail = " | ".join(http_errors) or "no response"
        raise XboxAuthError(
            f"Xbox Live authentication failed with both RPS ticket formats ({detail})"
        )

    async def auth_xsts(self, xbl_token):
        request_body = {
            "Properties": {
                "SandboxId": "RETAIL",
                "UserTokens": [xbl_token],
            },
            "RelyingParty": "rp://api.minecraftservices.com/",
            "TokenType": "JWT",
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        try:
            response = await self._post(XSTS_AUTH_URL, json=request_body, headers=headers)
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            try:
                error_data = response.json()
            except ValueError:
                raise XboxAuthError(f"XSTS authorization failed: {e}") from e
            xerr = error_data.get('XErr')
            message = (
                XSTS_ERROR_MESSAGES.get(xerr)
                or error_data.get('Message')
                or f"XSTS authorization failed (HTTP {response.status_code})"
            )
            raise XboxAuthError(message) from e

        return response.json()

    async def login_minecraft(self, user_hash, xsts_token):
        request_body = {
            "identityToken": f"XBL3.0 x={user_hash};{xsts_token}",
        }
        headers = {
            "Content-Type": "application/json",
        }

        response = await self._post(MC_LOGIN_URL, json=request_body, headers=headers)
        response.raise_for_status()
        return response.json()

    async def get_minecraft_pf(self, minecraft_access_token):
        headers = {
            "Authorization": f"Bearer {minecraft_access_token}",
        }

        response = await self._get(PROFILE_URL, headers=headers)
        if response.status_code == 404:
            raise MCAuthError(
                "This Microsoft account has no Minecraft profile "
                "(not purchased, or no character created yet)"
            )
        response.raise_for_status()
        return response.json()


class MCMSA:
    """Synchronous authenticator with the exact 1.1.0 API, kept for compatibility.

    Traditional calls such as MCMSA().start_auth() still work unchanged and
    return results directly, but every public auth method is marked with
    @deprecated and emits a runtime DeprecationWarning pointing to AsyncMCMSA.
    Uses a native blocking httpx.Client (no threads, no asyncio wrapper).
    """

    def __init__(self, client_id=None, client=None, timeout=DEFAULT_TIMEOUT):
        self.client_id = client_id or CLIENT_ID
        self.timeout = timeout
        self._owns_client = client is None
        self.client = client if client is not None else httpx.Client()

    def close(self):
        if self._owns_client:
            self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _post(self, url, **kwargs):
        return self.client.post(url, timeout=self.timeout, **kwargs)

    def _get(self, url, **kwargs):
        return self.client.get(url, timeout=self.timeout, **kwargs)

    @deprecated("Use AsyncMCMSA.start_auth with async/await instead of synchronous MCMSA.start_auth.")
    def start_auth(self):
        data = {
            "client_id": self.client_id,
            "scope": SCOPE,
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded"
        }
        response = self._post(DEVICE_CODE_URL, data=data, headers=headers)
        response.raise_for_status()
        return response.json()

    @deprecated("Use AsyncMCMSA.poll_microsoft_token with async/await instead of synchronous MCMSA.poll_microsoft_token.")
    def poll_microsoft_token(self, device_code_data):
        device_code = device_code_data['device_code']
        poll_interval = max(device_code_data.get('interval', 5), 5)
        expires_in = int(device_code_data.get('expires_in', 900))
        max_attempts = max(1, int(expires_in / poll_interval))

        for attempt in range(max_attempts):
            data = {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": self.client_id,
                "device_code": device_code,
            }
            headers = {
                "Content-Type": "application/x-www-form-urlencoded"
            }

            try:
                response = self._post(TOKEN_URL, data=data, headers=headers)
            except httpx.RequestError:
                if attempt == max_attempts - 1:
                    raise
                time.sleep(poll_interval)
                continue

            if response.status_code == 200:
                return response.json()

            try:
                error_data = response.json()
            except ValueError:
                raise MCAuthError(
                    f"Unexpected token response (HTTP {response.status_code})"
                )

            error = error_data.get('error')
            if error == 'authorization_pending':
                time.sleep(poll_interval)
            elif error == 'slow_down':
                poll_interval += 5
                time.sleep(poll_interval)
            else:
                message = (
                    error_data.get('error_description') or error
                    or f"Unknown device-code error (HTTP {response.status_code})"
                )
                raise OAuthError(message)

        raise AuthTimeoutError(
            "Authentication timeout - the user did not finish verification in time"
        )

    @deprecated("Use AsyncMCMSA.finish_auth with async/await instead of synchronous MCMSA.finish_auth.")
    def finish_auth(self, device_code_data):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            token_response = self.poll_microsoft_token(device_code_data)
            return self._exchange_microsoft_token(
                token_response['access_token'],
                token_response.get('refresh_token'),
            )

    @deprecated("Use AsyncMCMSA.refresh_auth with async/await instead of synchronous MCMSA.refresh_auth.")
    def refresh_auth(self, microsoft_refresh_token):
        data = {
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": microsoft_refresh_token,
            "scope": SCOPE,
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded"
        }

        response = self._post(TOKEN_URL, data=data, headers=headers)
        if response.status_code != 200:
            try:
                error_data = response.json()
            except ValueError:
                error_data = {}
            error = error_data.get('error') or f"HTTP {response.status_code}"
            description = (
                error_data.get('error_description')
                or "Failed to refresh the Microsoft token"
            )
            raise OAuthError(f"{error}: {description}")

        token_response = response.json()
        new_refresh_token = token_response.get('refresh_token', microsoft_refresh_token)
        return self._exchange_microsoft_token(
            token_response['access_token'], new_refresh_token
        )

    def _exchange_microsoft_token(self, microsoft_access_token, microsoft_refresh_token=None):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            xbl_data = self.auth_xbox_live(microsoft_access_token)
            xbl_token = xbl_data['Token']
            user_hash = xbl_data['DisplayClaims']['xui'][0]['uhs']

            xsts_data = self.auth_xsts(xbl_token)
            xsts_token = xsts_data['Token']

            mc_token_data = self.login_minecraft(user_hash, xsts_token)
            mc_access_token = mc_token_data['access_token']

            profile = self.get_minecraft_pf(mc_access_token)

        return {
            "tokens": {
                "microsoft_access_token": microsoft_access_token,
                "microsoft_refresh_token": microsoft_refresh_token,
                "xbl_token": xbl_token,
                "xsts_token": xsts_token,
                "minecraft_access_token": mc_access_token,
                "expires_in": mc_token_data['expires_in'],
            },
            "profile": profile,
        }

    @deprecated("Use AsyncMCMSA.auth_xbox_live with async/await instead of synchronous MCMSA.auth_xbox_live.")
    def auth_xbox_live(self, microsoft_access_token):
        attempts = [f"d={microsoft_access_token}", microsoft_access_token]
        http_errors = []

        for rps_ticket in attempts:
            request_body = {
                "Properties": {
                    "AuthMethod": "RPS",
                    "SiteName": "user.auth.xboxlive.com",
                    "RpsTicket": rps_ticket,
                },
                "RelyingParty": "http://auth.xboxlive.com",
                "TokenType": "JWT",
            }
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }

            try:
                response = self._post(XBL_AUTH_URL, json=request_body, headers=headers)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as e:
                http_errors.append(str(e))

        detail = " | ".join(http_errors) or "no response"
        raise XboxAuthError(
            f"Xbox Live authentication failed with both RPS ticket formats ({detail})"
        )

    @deprecated("Use AsyncMCMSA.auth_xsts with async/await instead of synchronous MCMSA.auth_xsts.")
    def auth_xsts(self, xbl_token):
        request_body = {
            "Properties": {
                "SandboxId": "RETAIL",
                "UserTokens": [xbl_token],
            },
            "RelyingParty": "rp://api.minecraftservices.com/",
            "TokenType": "JWT",
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        try:
            response = self._post(XSTS_AUTH_URL, json=request_body, headers=headers)
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            try:
                error_data = response.json()
            except ValueError:
                raise XboxAuthError(f"XSTS authorization failed: {e}") from e
            xerr = error_data.get('XErr')
            message = (
                XSTS_ERROR_MESSAGES.get(xerr)
                or error_data.get('Message')
                or f"XSTS authorization failed (HTTP {response.status_code})"
            )
            raise XboxAuthError(message) from e

        return response.json()

    @deprecated("Use AsyncMCMSA.login_minecraft with async/await instead of synchronous MCMSA.login_minecraft.")
    def login_minecraft(self, user_hash, xsts_token):
        request_body = {
            "identityToken": f"XBL3.0 x={user_hash};{xsts_token}",
        }
        headers = {
            "Content-Type": "application/json",
        }

        response = self._post(MC_LOGIN_URL, json=request_body, headers=headers)
        response.raise_for_status()
        return response.json()

    @deprecated("Use AsyncMCMSA.get_minecraft_pf with async/await instead of synchronous MCMSA.get_minecraft_pf.")
    def get_minecraft_pf(self, minecraft_access_token):
        headers = {
            "Authorization": f"Bearer {minecraft_access_token}",
        }

        response = self._get(PROFILE_URL, headers=headers)
        if response.status_code == 404:
            raise MCAuthError(
                "This Microsoft account has no Minecraft profile "
                "(not purchased, or no character created yet)"
            )
        response.raise_for_status()
        return response.json()
