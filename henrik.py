import asyncio
import contextvars
import os
import time
from urllib.parse import quote

import aiohttp

API = "https://api.henrikdev.xyz/valorant"
RETRY_STATUS = {429, 500, 502, 503, 504}

# ---------------------------------------------------------------- rate limiting
# The API reports how many requests are left in the current window (X-RateLimit-* headers). We send
# as fast as that allows, so small jobs finish in one burst. Without those headers we fall back to
# one request every HENRIK_GAP seconds.

background = contextvars.ContextVar("henrik_background", default=False)  # True inside background loops
RESERVE = 8             # background work leaves this much of each window for people waiting
_session = None
_remaining = None       # requests left in the window, None = unknown
_limit = None
_reset_at = 0.0
_seen_headers = False
_in_flight = 0
_users_waiting = 0
_last_request = 0.0


async def _wait_turn():
    global _remaining, _in_flight, _users_waiting, _last_request
    low_priority = background.get()
    if not low_priority:
        _users_waiting += 1
    try:
        while True:
            now = time.monotonic()
            if _remaining is not None and now >= _reset_at:
                _remaining = None  # new window; one request finds out what it allows
            if low_priority and _users_waiting:
                wait = 0.25
            elif _remaining is not None:
                reserve = min(RESERVE, (_limit or 4 * RESERVE) // 4) if low_priority else 0
                if _remaining > reserve:
                    break
                wait = min(max(_reset_at - now, 0.05), 1.0)
            elif not _seen_headers:
                wait = _last_request + float(os.getenv("HENRIK_GAP", "2.1")) - now
                if wait <= 0:
                    break
            elif _in_flight == 0:
                break
            else:
                wait = 0.05
            await asyncio.sleep(wait)
        if _remaining is not None:
            _remaining -= 1
        _in_flight += 1
        _last_request = time.monotonic()
    finally:
        if not low_priority:
            _users_waiting -= 1


def _number(headers, name):
    value = str(headers.get(name, "")).strip()
    return int(value) if value.isdigit() else None


def _note_limits(status, headers):
    """Update the window from a response. Called while that request still counts as in flight."""
    global _remaining, _limit, _reset_at, _seen_headers
    now = time.monotonic()
    left, reset = _number(headers, "X-RateLimit-Remaining"), _number(headers, "X-RateLimit-Reset")
    if status == 429:
        wait = max(reset or 0, _number(headers, "Retry-After") or 0) or 60
        _remaining, _reset_at, _seen_headers = 0, now + min(wait, 65) + 0.5, True
    elif left is not None and reset is not None:
        left -= _in_flight - 1  # requests already sent that this answer may not include
        same_window = _remaining is not None and now < _reset_at
        _remaining = min(_remaining, left) if same_window else left
        _limit = _number(headers, "X-RateLimit-Limit") or _limit
        _reset_at, _seen_headers = now + reset + 0.5, True


def _get_session():
    """One shared connection pool for the whole bot (faster, and kinder to the API)."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            headers={"Authorization": os.getenv("HENRIK_KEY", "")},
            timeout=aiohttp.ClientTimeout(total=25),
        )
    return _session


async def close():
    if _session is not None and not _session.closed:
        await _session.close()


async def _get(path, retries=2):
    """Call the HenrikDev API. Returns (status_code, json). Waits out rate limits, retries server
    hiccups with a short backoff, and never raises on network trouble (status 0 instead)."""
    global _in_flight
    delay, errors, limited = 3, 0, 0
    while True:
        await _wait_turn()
        try:
            async with _get_session().get(f"{API}{path}") as resp:
                _note_limits(resp.status, resp.headers)
                data = await resp.json(content_type=None)
                status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            status, data = 0, {"error": f"{type(e).__name__}"}
        finally:
            _in_flight -= 1
        if status == 429 and limited < 4:
            limited += 1  # _wait_turn now holds every request until the window resets
        elif (status == 0 or status in RETRY_STATUS and status != 429) and errors < retries:
            errors += 1
            await asyncio.sleep(delay)
            delay *= 2
        else:
            return status, data


async def get_account(name, tag):
    return await _get(f"/v1/account/{quote(name)}/{quote(tag)}")


async def get_mmr(region, name, tag):
    return await _get(f"/v2/mmr/{region}/{quote(name)}/{quote(tag)}")


async def get_matches(region, name, tag, size=10, start=0, mode="competitive"):
    """Recent matches, newest first. mode="all" returns every queue."""
    q = f"?size={size}&start={start}" + ("" if mode == "all" else f"&mode={mode}")
    return await _get(f"/v4/matches/{region}/pc/{quote(name)}/{quote(tag)}{q}")


async def get_stored_matches(region, puuid):
    """Summaries of every competitive game HenrikDev has stored for a player. Reaches further
    back than get_matches, but has no round data and can have holes."""
    return await _get(f"/v1/by-puuid/stored-matches/{region}/{puuid}?mode=competitive")


async def get_recent_rr(region, puuid):
    """Recent ranked games with their RR change. Used as a second list of match ids."""
    return await _get(f"/v2/by-puuid/mmr-history/{region}/pc/{puuid}")


async def get_stored_rr(region, puuid):
    """Every ranked RR change HenrikDev has stored for a player (a third list of match ids)."""
    return await _get(f"/v1/by-puuid/stored-mmr-history/{region}/{puuid}")


async def get_rank_record(region, puuid):
    """Rank record, including the number of games played in each act."""
    return await _get(f"/v3/by-puuid/mmr/{region}/pc/{puuid}")


async def get_account_by_puuid(puuid):
    return await _get(f"/v1/by-puuid/account/{puuid}")


async def get_match(region, match_id):
    """One full match (same shape as the items from get_matches)."""
    return await _get(f"/v4/match/{region}/{match_id}")


async def get_mmr_history(region, name, tag):
    """Per-game RR changes, newest first (used for the /rank chart)."""
    return await _get(f"/v1/mmr-history/{region}/{quote(name)}/{quote(tag)}")
