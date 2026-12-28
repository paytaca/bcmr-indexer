from fnmatch import fnmatchcase
from unittest import mock

from django.core.management import call_command

from bcmr_main import signals


CATEGORY = 'c' * 64
OTHER_CATEGORY = 'd' * 64
COMMITMENT = '00' * 8


class FakeRedis:

    def __init__(self, *keys):
        self.store = {key: b'1' for key in keys}

    def keys(self, pattern='*'):
        return [key for key in self.store if fnmatchcase(key, pattern)]

    def delete(self, *keys):
        removed = 0
        for key in keys:
            if self.store.pop(key, None) is not None:
                removed += 1
        return removed


def category_keys(category):
    return {
        f'registry:token:{category}',
        f'metadata:token:v2:{category}',
        f'metadata:token:v2:{category}:nft-type',
        f'identitysnapshot:{category}',
        f'tokencategorymetadata:{category}',
        f'nftmetadata:{category}:{COMMITMENT}',
    }


def test_clear_cache_command_clears_category_cts_keys():
    redis = FakeRedis(
        *category_keys(CATEGORY),
        *category_keys(OTHER_CATEGORY),
    )

    with mock.patch(
        'bcmr_main.management.commands.clear_cache.get_redis_client',
        return_value=redis,
    ):
        call_command('clear_cache', CATEGORY)

    assert set(redis.store) == category_keys(OTHER_CATEGORY)


def test_clear_cache_command_all_clears_cts_keys():
    redis = FakeRedis(*category_keys(CATEGORY), *category_keys(OTHER_CATEGORY))

    with mock.patch(
        'bcmr_main.management.commands.clear_cache.get_redis_client',
        return_value=redis,
    ):
        call_command('clear_cache', 'all')

    assert redis.store == {}


def test_registry_save_clears_category_cts_keys():
    redis = FakeRedis(
        *category_keys(CATEGORY),
        *category_keys(OTHER_CATEGORY),
        'registry:txid:0',
    )
    instance = mock.Mock()
    instance.contents = {
        'identities': {
            'authbase': {
                '2024-02-01T00:00:00Z': {
                    'token': {'category': CATEGORY},
                },
            },
        },
    }
    instance.txid = 'txid'
    instance.index = 0

    with mock.patch(
        'bcmr_main.signals.get_redis_client',
        return_value=redis,
    ):
        signals.clear_cache(sender=None, instance=instance)

    assert set(redis.store) == category_keys(OTHER_CATEGORY)
