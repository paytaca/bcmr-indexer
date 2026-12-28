from django.core.management.base import BaseCommand
from bcmr_main.utils import TOKEN_METADATA_CACHE_PREFIX, get_redis_client


class Command(BaseCommand):
    help = "Clear registries, token metadata, and CTS caches"

    def add_arguments(self, parser):
        parser.add_argument("category", nargs="+", type=str)

    def handle(self, *args, **options):
        client = get_redis_client()
        keys_to_delete = []
        if options.get('category'):
            category = options.get('category')[0]
            if category == 'all':
                keys_to_delete += client.keys('registry:token:*')
                keys_to_delete += client.keys('registry:*:*')
                keys_to_delete += client.keys('identitysnapshot:*')
                keys_to_delete += client.keys('tokencategorymetadata:*')
                keys_to_delete += client.keys('nftmetadata:*')
                for prefix in (TOKEN_METADATA_CACHE_PREFIX, 'metadata:token'):
                    keys_to_delete += client.keys(f'{prefix}:*')
            else:
                # Exact registry key (no sub-keys) and token keys: exact plus
                # any wildcard sub-keys, in the current and the
                # pre-`hasTokenPage` key namespaces
                keys_to_delete += client.keys(f'registry:token:{category}')
                keys_to_delete += client.keys(f'registry:token:{category}:*')
                for prefix in (TOKEN_METADATA_CACHE_PREFIX, 'metadata:token'):
                    keys_to_delete += client.keys(f'{prefix}:{category}')
                    keys_to_delete += client.keys(f'{prefix}:{category}:*')
                # CTS cache keys share the same Redis DB
                keys_to_delete += client.keys(f'identitysnapshot:{category}')
                keys_to_delete += client.keys(f'tokencategorymetadata:{category}')
                keys_to_delete += client.keys(f'nftmetadata:{category}:*')

        valid_keys = [k for k in keys_to_delete if k is not None]
        if valid_keys:
            client.delete(*valid_keys)

        if category == 'all':
            self.stdout.write('Cache cleared!')
        else:
            self.stdout.write(f'Cache cleared for category: {category}!')
