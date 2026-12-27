"""Unit tests for mcauth3. All network traffic is mocked or in-memory."""

import asyncio
import inspect
import json
import threading
import warnings
from urllib.parse import parse_qs
from unittest import mock

import pytest
import httpx

from mcauth3 import mcauth3 as mcauth3_mod
from mcauth3 import (
    MCMSA,
    AsyncMCMSA,
    MCAuthError,
    OAuthError,
    AuthTimeoutError,
    AuthCancelledError,
    XboxAuthError,
)

SYNC_V110_METHODS = [
    "start_auth",
    "poll_microsoft_token",
    "finish_auth",
    "refresh_auth",
    "auth_xbox_live",
    "auth_xsts",
    "login_minecraft",
    "get_minecraft_pf",
]


def run(coro):
    return asyncio.run(coro)


def make_response(status_code, payload=None):
    content = json.dumps(payload).encode("utf-8") if payload is not None else b""
    return httpx.Response(
        status_code, content=content, request=httpx.Request("POST", "https://test.local")
    )


def device_data(expires_in=900, interval=5):
    return {
        "user_code": "ABC12345",
        "device_code": "device_code_abc",
        "verification_uri": "https://www.microsoft.com/link",
        "expires_in": expires_in,
        "interval": interval,
    }


def xbl_data():
    return {"Token": "xbl_token", "DisplayClaims": {"xui": [{"uhs": "uhs_123"}]}}


# Async new API (AsyncMCMSA)

def test_async_default_and_custom_client_id():
    assert AsyncMCMSA().client_id == mcauth3_mod.CLIENT_ID
    assert AsyncMCMSA(client_id="my-custom-id").client_id == "my-custom-id"


def test_exception_hierarchy():
    for exc in (OAuthError, AuthTimeoutError, XboxAuthError, AuthCancelledError):
        assert issubclass(exc, MCAuthError)
    assert not issubclass(httpx.HTTPError, MCAuthError)


def test_async_context_manager_closes_only_owned_client():
    async def scenario():
        external = httpx.AsyncClient()
        try:
            async with AsyncMCMSA(client=external) as auth:
                assert auth.client is external
            assert not external.is_closed
        finally:
            await external.aclose()

        auth = AsyncMCMSA()
        async with auth:
            assert not auth.client.is_closed
        assert auth.client.is_closed

    run(scenario())


def test_async_full_flow_over_real_httpx_client_with_mock_transport():
    calls = []
    state = {"pending_sent": False}

    async def handler(request):
        body = (await request.aread()).decode()
        path = request.url.path
        calls.append(path)

        if path == "/consumers/oauth2/v2.0/devicecode":
            assert parse_qs(body)["client_id"] == [mcauth3_mod.CLIENT_ID]
            return httpx.Response(200, json=device_data())
        if path == "/consumers/oauth2/v2.0/token":
            if not state["pending_sent"]:
                state["pending_sent"] = True
                return httpx.Response(400, json={"error": "authorization_pending"})
            assert parse_qs(body)["grant_type"] == ["urn:ietf:params:oauth:grant-type:device_code"]
            return httpx.Response(200, json={"access_token": "ms_at", "refresh_token": "ms_rt"})
        if path == "/user/authenticate":
            assert json.loads(body)["Properties"]["RpsTicket"] == "d=ms_at"
            return httpx.Response(200, json=xbl_data())
        if path == "/xsts/authorize":
            assert json.loads(body)["Properties"]["UserTokens"] == ["xbl_token"]
            return httpx.Response(200, json={"Token": "xsts1"})
        if path == "/authentication/login_with_xbox":
            assert json.loads(body)["identityToken"] == "XBL3.0 x=uhs_123;xsts1"
            return httpx.Response(200, json={"access_token": "mc1", "expires_in": 86400})
        if path == "/minecraft/profile":
            assert request.headers["Authorization"] == "Bearer mc1"
            return httpx.Response(200, json={"id": "u", "name": "Steve"})
        return httpx.Response(404)

    async def scenario():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            async with AsyncMCMSA(client=client) as auth:
                device = await auth.start_auth()
                with mock.patch("asyncio.sleep", new_callable=mock.AsyncMock):
                    return await auth.finish_auth(device)

    result = run(scenario())
    assert result["profile"]["name"] == "Steve"
    tokens = result["tokens"]
    assert tokens["microsoft_access_token"] == "ms_at"
    assert tokens["microsoft_refresh_token"] == "ms_rt"
    assert tokens["minecraft_access_token"] == "mc1"
    assert len(calls) == 7


def test_async_slow_http_response_does_not_block_event_loop():
    async def slow_handler(request):
        await asyncio.sleep(0.15)
        return httpx.Response(200, json=device_data())

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
            auth = AsyncMCMSA(client=client)
            order = []

            async def ticker():
                for _ in range(3):
                    await asyncio.sleep(0.02)
                    order.append("tick")

            await asyncio.gather(auth.start_auth(), ticker())
            order.append("http_done")
            return order

    order = run(scenario())
    assert order[:3] == ["tick", "tick", "tick"]
    assert order[-1] == "http_done"


def test_async_start_auth_posts_device_code_endpoint():
    with mock.patch.object(AsyncMCMSA, "_post",
                           return_value=make_response(200, device_data())) as m_post:
        result = run(AsyncMCMSA().start_auth())
    assert result["user_code"] == "ABC12345"
    data = m_post.call_args.kwargs["data"]
    assert data["client_id"] == mcauth3_mod.CLIENT_ID
    assert data["scope"] == mcauth3_mod.SCOPE


def test_async_poll_pending_then_succeeds():
    pending = make_response(400, {"error": "authorization_pending"})
    ok = make_response(200, {"access_token": "at", "refresh_token": "rt"})
    with mock.patch.object(AsyncMCMSA, "_post", side_effect=[pending, ok]), \
         mock.patch("asyncio.sleep", new_callable=mock.AsyncMock) as m_sleep:
        result = run(AsyncMCMSA().poll_microsoft_token(device_data()))
    assert result["access_token"] == "at"
    m_sleep.assert_awaited_once_with(5)


def test_async_poll_survives_transient_network_error():
    with mock.patch.object(AsyncMCMSA, "_post",
                           side_effect=[httpx.ConnectError("reset"), make_response(200, {"access_token": "at"})]), \
         mock.patch("asyncio.sleep", new_callable=mock.AsyncMock):
        assert run(AsyncMCMSA().poll_microsoft_token(device_data()))["access_token"] == "at"


def test_async_poll_fails_fast_on_denied_and_expired():
    for err_name in ("authorization_denied", "expired_token"):
        denied = make_response(400, {"error": err_name})
        with mock.patch.object(AsyncMCMSA, "_post", return_value=denied) as m_post:
            with pytest.raises(OAuthError):
                run(AsyncMCMSA().poll_microsoft_token(device_data()))
        assert m_post.call_count == 1


def test_async_poll_timeout_and_slow_down_budget():
    slow = make_response(400, {"error": "slow_down"})
    with mock.patch.object(AsyncMCMSA, "_post", return_value=slow) as m_post, \
         mock.patch("asyncio.sleep", new_callable=mock.AsyncMock) as m_sleep:
        with pytest.raises(AuthTimeoutError):
            run(AsyncMCMSA().poll_microsoft_token(device_data(expires_in=20, interval=5)))
    assert m_post.call_count == 2
    assert [c.args[0] for c in m_sleep.await_args_list] == [10]


def test_async_poll_network_error_on_last_attempt():
    with mock.patch.object(AsyncMCMSA, "_post", side_effect=httpx.ConnectError("boom")):
        with pytest.raises(httpx.ConnectError):
            run(AsyncMCMSA().poll_microsoft_token(device_data(expires_in=5, interval=5)))


def test_async_task_cancellation_interrupts_sleep_and_http():
    async def scenario():
        pending = make_response(400, {"error": "authorization_pending"})
        with mock.patch.object(AsyncMCMSA, "_post", return_value=pending):
            task = asyncio.create_task(AsyncMCMSA().poll_microsoft_token(device_data()))
            await asyncio.sleep(0.05)
            t0 = asyncio.get_running_loop().time()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert asyncio.get_running_loop().time() - t0 < 1.0

        started = asyncio.Event()

        async def hanging_handler(request):
            started.set()
            await asyncio.sleep(60)
            return httpx.Response(200, json={})

        async with httpx.AsyncClient(transport=httpx.MockTransport(hanging_handler)) as client:
            task = asyncio.create_task(AsyncMCMSA(client=client).start_auth())
            await asyncio.wait_for(started.wait(), timeout=1)
            t0 = asyncio.get_running_loop().time()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert asyncio.get_running_loop().time() - t0 < 1.0

    run(scenario())


def test_async_cancel_event_behavior():
    async def scenario():
        pending = make_response(400, {"error": "authorization_pending"})
        cancel_event = threading.Event()
        asyncio.get_running_loop().call_later(0.05, cancel_event.set)
        with mock.patch.object(AsyncMCMSA, "_post", return_value=pending):
            await AsyncMCMSA().poll_microsoft_token(device_data(), cancel_event=cancel_event)

    with pytest.raises(AuthCancelledError):
        run(scenario())

    cancel_event = threading.Event()
    cancel_event.set()
    with mock.patch.object(AsyncMCMSA, "_post") as m_post:
        with pytest.raises(AuthCancelledError):
            run(AsyncMCMSA().poll_microsoft_token(device_data(), cancel_event=cancel_event))
    m_post.assert_not_called()


def test_async_refresh_auth_rotation_and_invalid():
    canned = {"tokens": {}, "profile": {"name": "P"}}
    with mock.patch.object(AsyncMCMSA, "_post",
                           return_value=make_response(200, {"access_token": "new_at"})), \
         mock.patch.object(AsyncMCMSA, "_exchange_microsoft_token",
                           new_callable=mock.AsyncMock, return_value=canned) as m_ex:
        assert run(AsyncMCMSA().refresh_auth("old_rt")) is canned
    m_ex.assert_awaited_once_with("new_at", "old_rt")

    err = make_response(400, {"error": "invalid_grant"})
    with mock.patch.object(AsyncMCMSA, "_post", return_value=err):
        with pytest.raises(OAuthError):
            run(AsyncMCMSA().refresh_auth("dead"))


def test_async_xbox_xsts_profile_steps():
    async def scenario():
        auth = AsyncMCMSA()
        with mock.patch.object(AsyncMCMSA, "_post",
                               side_effect=[make_response(401, {}), make_response(200, xbl_data())]) as m_post:
            assert (await auth.auth_xbox_live("ms"))["Token"] == "xbl_token"
        assert m_post.call_count == 2

        with mock.patch.object(AsyncMCMSA, "_post", side_effect=httpx.ConnectError("net")) as m_post:
            with pytest.raises(httpx.RequestError):
                await auth.auth_xbox_live("ms")
        assert m_post.call_count == 1

        with mock.patch.object(AsyncMCMSA, "_post",
                               return_value=make_response(400, {"XErr": 2148916235})):
            with pytest.raises(XboxAuthError) as exc:
                await auth.auth_xsts("xbl")
        assert "banned" in str(exc.value)

        with mock.patch.object(AsyncMCMSA, "_get", return_value=make_response(404)):
            with pytest.raises(MCAuthError) as exc:
                await auth.get_minecraft_pf("mc")
        assert "no Minecraft profile" in str(exc.value)

    run(scenario())


# Legacy 1.1.0 sync API (MCMSA)

def test_v110_mcmsa_signatures_and_deprecated_markers():
    assert not inspect.iscoroutinefunction(MCMSA.start_auth)
    assert inspect.iscoroutinefunction(AsyncMCMSA.start_auth)
    assert MCMSA("custom-id").client_id == "custom-id"
    assert MCMSA(client_id="custom-id").timeout == mcauth3_mod.DEFAULT_TIMEOUT

    for name in SYNC_V110_METHODS:
        sync_method = getattr(MCMSA, name)
        async_method = getattr(AsyncMCMSA, name)
        assert inspect.iscoroutinefunction(sync_method) is False
        assert isinstance(getattr(sync_method, "__deprecated__", None), str)
        assert "AsyncMCMSA" in sync_method.__deprecated__
        assert not hasattr(async_method, "__deprecated__")


def test_v110_each_public_method_warns_and_returns_plain_value():
    cases = [
        ("start_auth", "_post", make_response(200, device_data()), ()),
        ("poll_microsoft_token", "_post", make_response(200, {"access_token": "at"}), (device_data(),)),
        ("auth_xbox_live", "_post", make_response(200, xbl_data()), ("ms",)),
        ("auth_xsts", "_post", make_response(200, {"Token": "x"}), ("xbl",)),
        ("login_minecraft", "_post", make_response(200, {"access_token": "mc"}), ("uhs", "xsts")),
        ("get_minecraft_pf", "_get", make_response(200, {"name": "P"}), ("mc",)),
    ]
    for name, seam, response, args in cases:
        with mock.patch.object(MCMSA, seam, return_value=response):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                result = getattr(MCMSA(), name)(*args)
        assert not inspect.isawaitable(result)
        dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        assert len(dep) == 1 and "AsyncMCMSA" in str(dep[0].message)

    canned_token = {"access_token": "at", "refresh_token": "rt"}
    canned_result = {"tokens": {}, "profile": {"name": "P"}}
    with mock.patch.object(MCMSA, "poll_microsoft_token", return_value=canned_token), \
         mock.patch.object(MCMSA, "_exchange_microsoft_token", return_value=canned_result):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert MCMSA().finish_auth(device_data()) is canned_result
    assert len([w for w in caught if issubclass(w.category, DeprecationWarning)]) == 1

    with mock.patch.object(MCMSA, "_post", return_value=make_response(200, canned_token)), \
         mock.patch.object(MCMSA, "_exchange_microsoft_token", return_value=canned_result):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert MCMSA().refresh_auth("rt") is canned_result
    assert len([w for w in caught if issubclass(w.category, DeprecationWarning)]) == 1


def test_v110_traditional_unmodified_style_script():
    def handler(request):
        path = request.url.path
        if path == "/consumers/oauth2/v2.0/devicecode":
            return httpx.Response(200, json=device_data())
        if path == "/consumers/oauth2/v2.0/token":
            return httpx.Response(200, json={"access_token": "ms_at", "refresh_token": "ms_rt"})
        if path == "/user/authenticate":
            return httpx.Response(200, json=xbl_data())
        if path == "/xsts/authorize":
            return httpx.Response(200, json={"Token": "xsts1"})
        if path == "/authentication/login_with_xbox":
            return httpx.Response(200, json={"access_token": "mc1", "expires_in": 86400})
        if path == "/minecraft/profile":
            return httpx.Response(200, json={"id": "u", "name": "Steve"})
        return httpx.Response(404)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with MCMSA(client=httpx.Client(transport=httpx.MockTransport(handler))) as auth:
            device_info = auth.start_auth()
            result = auth.finish_auth(device_info)
            refreshed = auth.refresh_auth(result["tokens"]["microsoft_refresh_token"])

    assert isinstance(result, dict) and not inspect.isawaitable(result)
    assert result["profile"]["name"] == "Steve"
    assert refreshed["tokens"]["minecraft_access_token"] == "mc1"
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 3 and all("AsyncMCMSA" in str(w.message) for w in dep)


def test_v110_sync_errors_and_time_sleep_polling():
    denied = make_response(400, {"error": "authorization_denied", "error_description": "no"})
    with mock.patch.object(MCMSA, "_post", return_value=denied):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            with pytest.raises(OAuthError):
                MCMSA().poll_microsoft_token(device_data())

    with mock.patch.object(MCMSA, "_get", return_value=make_response(404)):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            with pytest.raises(MCAuthError):
                MCMSA().get_minecraft_pf("mc")

    pending = make_response(400, {"error": "authorization_pending"})
    ok = make_response(200, {"access_token": "at"})
    with mock.patch.object(MCMSA, "_post", side_effect=[pending, ok]), \
         mock.patch.object(mcauth3_mod.time, "sleep") as m_sleep:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            assert MCMSA().poll_microsoft_token(device_data())["access_token"] == "at"
    m_sleep.assert_called_once_with(5)
