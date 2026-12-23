"""Self-check for Spotify auth recovery. Run from the project folder: python -m tests.test_auth"""
import json
import os
import socket
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import spotify_matrix as sm


def reply(status, body):
    return sm.HttpResponse(status, Message(), json.dumps(body).encode())


def client(cache, responses):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append(url)
        return responses.pop(0)

    sm.http_request = fake_request
    spotify = sm.SpotifyClient("id", "secret", "http://127.0.0.1:8888/callback", cache, False, 5)
    return spotify, calls


def main():
    with tempfile.TemporaryDirectory() as folder:
        cache = Path(folder) / "token.json"
        expired = json.dumps({"access_token": "old", "refresh_token": "r", "expires_at": 0})
        fresh = {"access_token": "new", "expires_in": 3600}

        # Refreshing keeps the old refresh token and saves the result.
        cache.write_text(expired)
        spotify, _ = client(cache, [reply(200, fresh)])
        spotify.authorize()
        saved = json.loads(cache.read_text())
        assert (saved["access_token"], saved["refresh_token"]) == ("new", "r")
        assert [path.name for path in Path(folder).iterdir()] == ["token.json"]
        if os.name == "posix":
            assert stat.S_IMODE(cache.stat().st_mode) == 0o600

        # An unwritable cache still leaves a working token in memory.
        blocker = Path(folder) / "file"
        blocker.write_text("")
        spotify, calls = client(blocker / "token.json", [reply(200, fresh)])
        spotify.token = json.loads(expired)
        spotify.authorize()
        spotify.authorize()
        assert spotify.token["access_token"] == "new" and len(calls) == 1

        # A corrupt cache is moved aside and means logging in again.
        for bad in ("", "{\"access", "[]", "{}"):
            cache.write_text(bad)
            assert client(cache, [])[0].token is None
            assert not cache.exists()
            assert (Path(folder) / "token.json.corrupt").read_text() == bad

        # A revoked refresh token triggers a new login; other failures do not.
        cache.write_text(expired)
        for error, logins in (("invalid_grant", 1), ("server_error", 0)):
            spotify, _ = client(cache, [reply(400, {"error": error})])
            seen = []
            spotify._authorize = lambda: seen.append(1) or {"access_token": "x", "expires_at": 9e12}
            try:
                spotify.authorize()
            except RuntimeError:
                assert not logins
            assert len(seen) == logins

        # A persistent 401 is retried once, then reported.
        spotify, calls = client(cache, [reply(401, {}), reply(200, fresh), reply(401, {})])
        spotify.token = {"access_token": "a", "refresh_token": "r", "expires_at": 9e12}
        try:
            spotify.get_currently_playing()
            raise AssertionError("expected a failure")
        except RuntimeError:
            assert len(calls) == 3

        # Every problem is explained without raw server replies.
        for error, words in (
            (sm.RateLimited(7200), "about 120 minutes"),
            (urllib.error.URLError("no route"), "internet connection"),
            (RuntimeError('HTTP 403: {"x"}'), "Premium"),
            (RuntimeError('HTTP 400: {"error":"invalid_client"}'), "Client ID"),
            (RuntimeError("HTTP 503: {}"), "having problems"),
            (ValueError("{odd}"), "Something went wrong"),
        ):
            assert words in sm.explain_problem(error) and "{" not in sm.explain_problem(error), error

        # A rate limit keeps the current art and waits as long as Spotify asks.
        limited = reply(429, {})
        limited.headers["Retry-After"] = "7"
        spotify, _ = client(cache, [limited])
        spotify.token = {"access_token": "a", "expires_at": 9e12}
        art = object()
        state = sm.SharedPlaybackState("url", art, True)
        waits = []

        class StopAfterOneWait(threading.Event):
            def wait(self, timeout=None):
                waits.append(timeout)
                self.set()

        sm.poll_spotify(spotify, state, threading.Lock(), StopAfterOneWait(), 2.0)
        assert waits == [7] and state.image is art and state.is_playing

    # A callback with the wrong state is rejected without ending the login.
    server = sm.LocalCallbackServer("127.0.0.1", 0, "/callback", "good")
    result = []
    waiter = threading.Thread(target=lambda: result.append(server.wait_for_code(10)), daemon=True)
    waiter.start()
    base = f"http://127.0.0.1:{server.server.server_port}/callback"
    try:
        urllib.request.urlopen(f"{base}?state=bad&code=evil", timeout=5)
        raise AssertionError("expected HTTP 400")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
    urllib.request.urlopen(f"{base}?state=good&code=real", timeout=5).close()
    waiter.join(5)
    assert result == ["real"]

    # A pasted address needs the right state and a code.
    server = sm.LocalCallbackServer("127.0.0.1", 0, "/callback", "good")
    for query, status in (("", 400), ("state=bad&code=x", 400), ("state=good", 400), ("state=good&code=x", 200)):
        assert server.accept(query)[0] == status
        assert (server.code == "x") == (status == 200)
    server.server.server_close()

    # The login gives up after the timeout, even with an idle connection open.
    server = sm.LocalCallbackServer("127.0.0.1", 0, "/callback", "good")
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", server.server.server_port)):
        try:
            server.wait_for_code(0.5)
            raise AssertionError("expected a timeout")
        except RuntimeError as exc:
            assert "timed out" in str(exc)
    assert time.monotonic() - started < 5
    print("auth checks passed")


if __name__ == "__main__":
    main()
