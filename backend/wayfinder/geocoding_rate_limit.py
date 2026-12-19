import logging
import time
from functools import lru_cache

from django.conf import settings
from redis import Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)

RATE_LIMIT_KEY = "wayfinder:tencent-geocoding:rate-limit"
INTERVAL_MS = 210
MAX_WAIT_SECONDS = 10

ACQUIRE_SCRIPT = """
local result = redis.call('SET', KEYS[1], '1', 'NX', 'PX', ARGV[1])
if result then
    return 0
end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 1 then
    return 1
end
return ttl
"""


class RateLimitError(Exception):
    pass


@lru_cache(maxsize=1)
def rate_limit_redis():
    return Redis.from_url(settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=2)


def acquire_tencent_request_slot():
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    client = rate_limit_redis()
    while True:
        try:
            wait_ms = client.eval(ACQUIRE_SCRIPT, 1, RATE_LIMIT_KEY, INTERVAL_MS)
        except RedisError:
            log.warning("Tencent request rate limiter unavailable")
            raise RateLimitError("Tencent request rate limiter is unavailable.") from None
        if wait_ms == 0:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0 or wait_ms / 1000 > remaining:
            log.warning("Tencent request rate limiter timed out")
            raise RateLimitError("Tencent request rate limit wait timed out.")
        time.sleep(max(wait_ms / 1000, 0.001))
