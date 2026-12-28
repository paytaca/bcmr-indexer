import json

from rest_framework.views import APIView
from django.http import JsonResponse
from bcmr_main.models import Token
from bcmr_main.tasks import update_registry_and_nft_cache
from bcmr_main.utils import cache_token_metadata, get_latest_registry_for_category, get_redis_client, latest_identity_snapshot, token_metadata_cache_key, transform_to_paytaca_expected_format

# Only refresh a cached entry in the background at most this often, so a hot
# token endpoint doesn't enqueue one task per request.
REFRESH_INTERVAL = 60 * 5

class TokenView(APIView):

    def get(self, request, *args, **kwargs):
        category = kwargs.get('category', '')
        token = Token.objects.filter(category=category)
        
        if not token.exists():
            return JsonResponse({'error': 'category not found'}, safe=False, status=404)
        
        response = {
            'category': category,
            'error': 'no valid metadata found'
        }

        is_nft = token[0].is_nft

        nft_type_key = kwargs.get('type_key', '') 
        
        client = get_redis_client()
        cache_key = token_metadata_cache_key(category, nft_type_key)
        cached_response = client.get(cache_key)

        if cached_response:
            response = json.loads(cached_response)

            refresh_key = f'cache-refresh:{cache_key}'
            if client.set(refresh_key, 1, nx=True, ex=REFRESH_INTERVAL):
                update_registry_and_nft_cache.delay(category, nft_type_key)
        else:
            r = get_latest_registry_for_category(category)
            if r:
                identity_snapshot = latest_identity_snapshot(
                    r.contents['identities'][category]
                )

                if identity_snapshot:
                    response, nft_type_key_exists = transform_to_paytaca_expected_format(identity_snapshot, nft_type_key, is_nft)
                    cache_token_metadata(client, cache_key, response, nft_type_key, nft_type_key_exists)

        return JsonResponse(response, safe=False)
