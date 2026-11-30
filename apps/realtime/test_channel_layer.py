"""The Redis channel layer must not time out its own blocking read (production WebSockets, V2-011).

redis-py 8 reads with a 5-second socket timeout by default, and channels-redis blocks for up to 5
seconds waiting for a message, so quiet WebSockets crashed every 5 seconds on the droplet. Tests run
on the in-memory layer, so this checks the settings and the pool they produce without a Redis server.
"""

from channels_redis.core import RedisChannelLayer
from channels_redis.utils import create_pool
from django.conf import settings
from django.test import SimpleTestCase


class RedisChannelLayerTimeoutTests(SimpleTestCase):
    def test_reads_may_take_longer_than_the_layers_own_wait(self):
        self.assertGreater(settings.CHANNEL_REDIS_SOCKET_TIMEOUT_SECONDS, RedisChannelLayer.brpop_timeout)

    def test_the_pool_is_built_with_that_timeout(self):
        pool = create_pool(
            {
                "address": "redis://redis:6379/0",
                "socket_timeout": settings.CHANNEL_REDIS_SOCKET_TIMEOUT_SECONDS,
            }
        )

        self.assertEqual(pool.connection_kwargs["socket_timeout"], settings.CHANNEL_REDIS_SOCKET_TIMEOUT_SECONDS)
