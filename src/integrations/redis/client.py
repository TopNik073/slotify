import hashlib
import json
import secrets

from typing import Annotated
from typing import Any

from fastapi.params import Depends
from redis.asyncio import Redis

from src.core.config import config
from src.exceptions import RedisException
from src.integrations.redis.connection import get_redis


class RedisClient:
    def __init__(
        self,
        redis_client: Annotated[Redis, Depends(get_redis)],
    ):
        self._redis = redis_client

    async def reserve_auth_email(self, email: str) -> int:
        """Atomically enforce a shared cooldown and rolling hourly limit for all code types."""
        digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
        # The hash tag also keeps both keys in one slot on Redis Cluster.
        prefix = f'auth:mail:{{{digest}}}'
        script = """
        local clock = redis.call('TIME')
        local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
        local cooldown = redis.call('PTTL', KEYS[1])
        if cooldown > 0 then return math.ceil(cooldown / 1000) end
        redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - 3600)
        if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then
            local oldest = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
            return math.max(1, math.ceil(tonumber(oldest[2]) + 3600 - now))
        end
        redis.call('SET', KEYS[1], '1', 'EX', ARGV[1])
        redis.call('ZADD', KEYS[2], now, ARGV[3])
        redis.call('EXPIRE', KEYS[2], 3600)
        return 0
        """
        return int(
            await self._redis.eval(
                script,
                2,
                f'{prefix}:cooldown',
                f'{prefix}:hour',
                config.AUTH_CODE_COOLDOWN,
                config.AUTH_CODE_HOURLY_LIMIT,
                secrets.token_hex(16),
            )
        )

    async def consume_auth_code(self, key: str, code: str) -> tuple[str, dict | None]:
        """One-use codes and attempt accounting must remain atomic across workers."""
        script = """
        local data = redis.call('GET', KEYS[1])
        if not data then return {'expired', ''} end
        local session = cjson.decode(data)
        if session.code == ARGV[1] then
            redis.call('DEL', KEYS[1])
            return {'ok', data}
        end
        session.attempts = (session.attempts or 0) + 1
        if session.attempts >= tonumber(ARGV[2]) then
            redis.call('DEL', KEYS[1])
            return {'exhausted', ''}
        end
        redis.call('SET', KEYS[1], cjson.encode(session), 'KEEPTTL')
        return {'invalid', ''}
        """
        status, data = await self._redis.eval(script, 1, key, code, config.AUTH_CODE_ATTEMPTS)
        if isinstance(status, bytes):
            status = status.decode()
        return status, json.loads(data) if data else None

    async def get(self, key: str) -> dict[str, Any] | None:
        value = await self._redis.get(key)
        if value is None:
            return None

        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError) as exc:
            raise RedisException from exc

    async def set(
        self,
        key: str,
        value: dict[str, Any],
        expire: int | None = config.DEFAULT_CACHE_TTL,
    ) -> None:
        if value is None:
            return

        data = json.dumps(value, default=str)

        if expire:
            await self._redis.set(key, data, ex=expire)
        else:
            await self._redis.set(key, data)

    async def delete(self, key: str) -> None:
        await self._redis.delete(key)

    async def exists(self, key: str) -> bool:
        return await self._redis.exists(key) > 0

    async def update(
        self,
        key: str,
        value: Any,
        expire: int = config.DEFAULT_CACHE_TTL,
    ) -> None:
        await self.set(key, value, expire=expire)

    async def hset(
        self,
        key: str,
        mapping: dict,
    ) -> None:
        await self._redis.hset(key, mapping=mapping)

    async def hgetall(self, key: str) -> dict:
        return await self._redis.hgetall(key)

    async def hget(
        self,
        key: str,
        field: str,
    ) -> Any:
        return await self._redis.hget(key, field)

    async def sadd(
        self,
        key: str,
        *values,
    ) -> int:
        return await self._redis.sadd(key, *values)

    async def scard(self, key: str) -> int:
        return await self._redis.scard(key)

    async def sismember(
        self,
        key: str,
        value,
    ) -> bool:
        return bool(await self._redis.sismember(key, value))

    async def expire(
        self,
        key: str,
        seconds: int,
    ) -> None:
        await self._redis.expire(key, seconds)
