import httpx

_client: httpx.AsyncClient | None = None


async def init_http() -> None:
    global _client
    _client = httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )


async def close_http() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def get_http() -> httpx.AsyncClient:
    if _client is None:
        raise RuntimeError("HTTP client not initialised — call init_http() during app startup")
    return _client
