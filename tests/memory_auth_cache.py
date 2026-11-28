"""Repository test double. An explicit integration run uses real Redis/Lua instead."""

import fnmatch
import time

from src.core.config import config


class MemoryAuthCache:
    def __init__(self):
        self.data = {}
        self.deadlines = {}

    async def get(self, key):
        if self.deadlines.get(key, float('inf')) <= time.monotonic():
            await self.delete(key)
        return self.data.get(key)

    async def set(self, key, value, expire=None):
        self.data[key] = value
        if expire:
            self.deadlines[key] = time.monotonic() + expire

    async def delete(self, key):
        self.data.pop(key, None)
        self.deadlines.pop(key, None)

    async def keys(self, pattern):
        return [key for key in self.data if fnmatch.fnmatch(key, pattern)]

    async def reserve_auth_email(self, email):
        now = time.monotonic()
        prefix = f'auth:mail:{email.strip().lower()}'
        cooldown = f'{prefix}:cooldown'
        if self.deadlines.get(cooldown, 0) > now:
            return max(1, int(self.deadlines[cooldown] - now))
        history = [stamp for stamp in self.data.get(f'{prefix}:hour', []) if stamp > now - 3600]
        if len(history) >= config.AUTH_CODE_HOURLY_LIMIT:
            return max(1, int(history[0] + 3600 - now))
        self.data[f'{prefix}:hour'] = [*history, now]
        self.data[cooldown] = True
        self.deadlines[cooldown] = now + config.AUTH_CODE_COOLDOWN
        return 0

    async def consume_auth_code(self, key, code):
        data = await self.get(key)
        if data is None:
            return 'expired', None
        if data['code'] == code:
            await self.delete(key)
            return 'ok', data
        data['attempts'] = data.get('attempts', 0) + 1
        if data['attempts'] >= config.AUTH_CODE_ATTEMPTS:
            await self.delete(key)
            return 'exhausted', None
        return 'invalid', None

    async def aclose(self):
        pass
