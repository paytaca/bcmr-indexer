from dataclasses import dataclass
from typing import Optional
import base64
import binascii
import json

from django.conf import settings
from django.db.models import F
from django.utils import timezone
from requests.adapters import HTTPAdapter, Retry
from urllib3.exceptions import LocationParseError, MaxRetryError
from bcmr_main.models import *
from dateutil import parser
from datetime import datetime
from decouple import config
import pytz
import random
import requests
import logging
import redis

LOGGER = logging.getLogger(__name__)

# Shared Redis connection pool — one pool per process, reused across requests.
_redis_pool = redis.ConnectionPool(
    host=config('REDIS_HOST', 'redis'),
    port=config('REDIS_PORT', cast=int, default=6379),
    db=3,
    decode_responses=False,
    max_connections=20,
)

def get_redis_client():
    """Return a Redis client backed by the shared connection pool."""
    return redis.Redis(connection_pool=_redis_pool)


# Token payloads are schema-versioned inside the key: bump the version when the
# response shape changes so entries written by an older deployment (with 24h
# TTLs) cannot be served in place of the new shape.
TOKEN_METADATA_CACHE_PREFIX = 'metadata:token:v2'

# Missing NFT type keys are cached for a short time so a default payload does
# not mask a type that gets published later.
TOKEN_METADATA_TTL = 60 * 60 * 24
MISSING_NFT_TYPE_TTL = 60 * 15


def token_metadata_cache_key(category, nft_type_key=''):
    """Cache key for the Paytaca-format token payload of ``category``."""
    key = f'{TOKEN_METADATA_CACHE_PREFIX}:{category}'
    if nft_type_key:
        key += f':{nft_type_key}'
    return key


def cache_token_metadata(client, cache_key, response, nft_type_key, nft_type_key_exists):
    """Store a Paytaca-format token payload in Redis with the appropriate TTL."""
    ttl = (
        MISSING_NFT_TYPE_TTL
        if nft_type_key and not nft_type_key_exists
        else TOKEN_METADATA_TTL
    )
    client.set(cache_key, json.dumps(response), ex=ttl)


def latest_identity_snapshot(identity_snapshots):
    """Return the latest identity snapshot from a BCMR identity history.

    Handles both the standard timestamp-keyed dict and the non-standard list
    form some registries publish. Returns None when no snapshot exists.
    """
    if isinstance(identity_snapshots, list):
        return identity_snapshots[0] if identity_snapshots else None
    if not isinstance(identity_snapshots, dict) or not identity_snapshots:
        return None
    parsed = []
    for key in identity_snapshots:
        try:
            parsed.append((parser.parse(key), key))
        except (TypeError, ValueError):
            pass
    latest_key = max(parsed)[1] if parsed else list(identity_snapshots.keys())[-1]
    return identity_snapshots[latest_key]


def get_latest_registry_for_category(category):
    """Return the most recently published registry for ``category``.

    ``publisher_id`` is a foreign key, not a publication order: a registry
    published from a lower-ID identity output can be newer than one published
    from a higher-ID output. Ordering by it can therefore return a stale
    registry and hide metadata added by a later publication (for example a
    ``token-page`` extension). Publication time is the authoritative order;
    the row id breaks ties and orders rows without a timestamp.
    """
    return (
        Registry.objects.filter(
            contents__identities__has_key=category,
            publisher__identities__contains=[category],
        )
        .order_by(F('date_created').desc(nulls_last=True), F('id').desc())
        .first()
    )


def timestamp_to_date(timestamp):
    return datetime.fromtimestamp(timestamp).replace(tzinfo=pytz.utc)


def normalize_bcmr_url(url):
    """Add the scheme an OP_RETURN publication omits.

    Publishers push either a domain (``api.example.com``) or an IPFS CID; the
    scheme is implied by whether the value has dots.
    """
    if not url:
        return ''
    if '.' in url:
        if not url.startswith('https://'):
            return 'https://' + url
    elif not url.startswith('ipfs://'):
        return 'ipfs://' + url
    return url


def normalize_ipfs_cid(cid):
    """Return a gateway-friendly encoding for CIDv1 base64url CIDs.

    IPFS multibase prefixes are different encodings of the same CID bytes.
    Pinata rejects the base64url ``u`` form with ``ERR_ID:00004`` while
    accepting the equivalent base32 form, so convert it before building gateway
    URLs.
    """
    if not cid.startswith('u') or '/' in cid:
        return cid
    encoded = cid[1:]
    try:
        raw = base64.b64decode(
            (encoded + '=' * (-len(encoded) % 4)).encode('ascii'),
            altchars=b'-_',
            validate=True,
        )
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return cid
    if len(raw) < 2 or raw[0] != 1:  # CIDv1
        return cid
    return 'b' + base64.b32encode(raw).decode('ascii').lower().rstrip('=')


def _request_url(url):
    response = None
    try:
        session = requests.Session()
        retries = Retry(
            total=3,
            backoff_factor=0.1,
            status_forcelist=(429, 500, 502, 503, 504),
        )
        session.mount('https://', HTTPAdapter(max_retries=retries))
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
            "Referer": "https://bcmr.paytaca.com",
        }
        LOGGER.info('Downloading from: ' + url)
        response = session.get(url, timeout=30, headers=headers)
    except MaxRetryError:
        pass
    except requests.exceptions.RetryError:
        pass
    except requests.exceptions.ConnectionError:
        pass
    except requests.exceptions.InvalidURL:
        pass
    except LocationParseError:
        pass
    except Exception as e:
        pass
    return response


def download_url(url):
    response = None
    ipfs_cid = None 

    if url.startswith('ipfs://'):
        ipfs_cid = url.split('ipfs://')[1]

    # Temporarily use other gateway for nftstorage.link
    if url.startswith('https://nftstorage.link/ipfs') or url.startswith('nftstorage.link/ipfs'):
        ipfs_cid_index = url.index('ipfs') + 5 
        ipfs_cid = url[ipfs_cid_index:]

    if ipfs_cid:
        ipfs_cid = normalize_ipfs_cid(ipfs_cid)
        ipfs_gateways = [
            "w3s.link",
            "nftstorage.link",
            "ipfs.filebase.io",
        ]
        if settings.PINATA_GATEWAY_TOKEN:
            ipfs_gateways.insert(0, "ipfs.paytaca.com")
        last_response = None
        for ipfs_gateway in ipfs_gateways:
            final_url = f'https://{ipfs_gateway}/ipfs/{ipfs_cid}'
            if ipfs_gateway == 'ipfs.paytaca.com':
                final_url += f'?pinataGatewayToken={settings.PINATA_GATEWAY_TOKEN}'
            response = _request_url(final_url)
            if response and response.status_code == 200:
                return response
            if response is not None:
                last_response = response
        response = last_response
    else:
        response = _request_url(url)
    return response


def send_webhook_token_update(category, index, txid, commitment=None, capability=None):
    if settings.WATCHTOWER_WEBHOOK_URL:
        token = Token.objects.get(
            category=category,
            commitment=commitment,
            capability=capability
        )
        info_dict = {
            'index': index,
            'txid': txid,
            'category': category,
            'is_nft': token.is_nft,
            'commitment': commitment,
            'capability': capability
        }

        url = f'{settings.WATCHTOWER_WEBHOOK_URL}/webhook/'
        _ = requests.post(url, json=info_dict)


def save_token(
    txid,
    category,
    amount,
    commitment=None,
    capability=None,
    is_nft=False,
    date_created=None
):
    token, created = Token.objects.get_or_create(
        category=category,
        commitment=commitment,
        capability=capability
    )
    if created:
        token.amount = amount
        token.debut_txid = txid
        token.date_created = date_created
    # Always update is_nft, even for existing tokens
    token.is_nft = is_nft
    token.save()


def save_output(
    txid,
    block,
    address,
    authbase=False,
    genesis=False,
    spender=None,
    identities=None,
    date=None
):
    output, created = IdentityOutput.objects.get_or_create(txid=txid)

    # used get or create only on txid & category, for the case of using the rescan_cashtoken_blocks script for existing txns
    output.block = block
    output.address = address
    output.authbase = authbase
    output.genesis = genesis
    output.identities = identities
    output.date = date

    if spender:
        output.spender = IdentityOutput.objects.get(txid=spender)
        output.spent = True

    output.save()

def save_ownership(
    category,
    txid,
    address,
    amount,
    spends
):
    pass


def fetch_authchain_length_from_chaingraph(token_id):
    url = 'https://gql.chaingraph.pat.mn/v1/graphql'
    headers = {
        'Content-Type': 'application/json',
    }
    query = """query {transaction(where:{hash:{_eq:\"\\\\x%s\"}}){hash authchains{authhead{hash},authchain_length}}}""" % token_id
    body = {
        'operationName': None,
        'variables': {},
        'query': query,
    }

    response = requests.post(url, headers=headers, json=body)
    
    if response.status_code != 200:
        return print(f'Error {response.status_code} getting authchain of {token_id}')
    
    response = response.json()

    return response['data']['transaction'][0]['authchains'][0]['authchain_length']
    

def fetch_authchain_from_chaingraph(token_id, sort='asc', offset=0):
  """
  Fetches the authchain of the token_id from chaingraph
  Args:
    token_id (str): A string representing the token ID.
  Returns:
    list: The authchain, with index 0 = the authbase and last index = authhead
  """

  url = 'https://gql.chaingraph.pat.mn/v1/graphql'
  headers = {
      'Content-Type': 'application/json',
  }
  query = """{transaction(where:{hash:{_eq:\"\\\\x%s\"}}){hash authchains{authhead{hash}, authchain_length migrations(order_by:{migration_index:%s}, offset:%s){transaction{hash inputs(where:{outpoint_index:{_eq:\"0\"}}){outpoint_index}outputs{output_index locking_bytecode}}}}}}""" % (token_id, sort, offset)
  body = {
      'operationName': None,
      'variables': {},
      'query': query,
  }

  response = requests.post(url, headers=headers, json=body)
  
  if response.status_code != 200:
    return print(f'Error {response.status_code} getting authchain of {token_id}')
  
  response = response.json()
  authchain = []
  migrations = None
  
  try:
    migrations = response['data']['transaction'][0]['authchains'][0]['migrations']
  except KeyError as e:
    LOGGER.info(f'Error @fetch_authchain_from_chaingraph no migrations found for {token_id}')
    LOGGER.info(e)  
  
  if migrations:
    authchain = list(map(lambda x: x['transaction'][0]['hash'].replace('\\x',''), migrations))
  return authchain


def fetch_authhead_from_chaingraph(token_id):
    url = 'https://gql.chaingraph.pat.mn/v1/graphql'
    headers = {
        'Content-Type': 'application/json',
    }
    query = """query {transaction(where:{hash:{_eq:"\\\\x%s"}}){hash authchains{authhead{hash,identity_output{fungible_token_amount}},authchain_length}}}""" % token_id
    body = {
        'operationName': None,
        'variables': {},
        'query': query,
    }

    response = requests.post(url, headers=headers, json=body)
    
    if response.status_code != 200:
        return LOGGER.info(f'Error {response.status_code} getting authhead of {token_id}')
    
    response = response.json()
    authhead = None

    try:
        authhead = response['data']['transaction'][0]['authchains'][0]['authhead']
        if authhead:
            authhead = authhead['hash'].replace('\\x','')
    except KeyError as e:
        LOGGER.info(e)
    
    return authhead

def fetch_authchain_pub_from_chaingraph(token_id, sort='asc', offset=0):
    """
    Fetches chain of publications only.
    """
    url = 'https://gql.chaingraph.pat.mn/v1/graphql'
    headers = {
        'Content-Type': 'application/json',
    }
    
    op = "6a04%"
    query = """query {transaction(where:{hash:{_eq:\"\\\\x%s\"}}){hash authchains{authhead{hash}, authchain_length migrations(where: {transaction: {outputs: {locking_bytecode_pattern: { _like: \"%s\" }}}},order_by:{migration_index:%s},offset: %s){transaction{hash inputs(where:{outpoint_index:{_eq:"0"}}){outpoint_index}outputs(where: { locking_bytecode_pattern: { _like: \"%s\" } }){output_index locking_bytecode}}}}}}""" % (token_id, op, sort, offset, op)
    body = {
        'operationName': None,
        'variables': {},
        'query': query,
    }

    response = requests.post(url, headers=headers, json=body)
  
    if response.status_code != 200:
        return print(f'Error {response.status_code} getting authchain of {token_id}')
    
    response = response.json()
    authchain = []
    migrations = None

    try:
        migrations = response['data']['transaction'][0]['authchains'][0]['migrations']
    except KeyError as e:
        LOGGER.info(f'Error @fetch_authchain_pub_from_chaingraph no migrations found for {token_id}')
        LOGGER.info(e)
    
    if migrations:
        authchain = list(map(lambda x: x['transaction'][0]['hash'].replace('\\x',''), migrations))
    return authchain

def is_authhead(token_id, identity_output_txid):
    """Check an authhead via Chaingraph.

    This is the remote/Chaingraph variant. The local, database-backed
    equivalent is ``bcmr_main.authchain.is_local_authhead``.
    """
    authhead = fetch_authhead_from_chaingraph(token_id)
    return (identity_output_txid == authhead, authhead)

def transform_to_paytaca_expected_format(identity_snapshot, nft_type_key, is_nft):
    """Add Paytaca-specific fields to ``identity_snapshot``.

    Mutates and returns ``identity_snapshot`` in place; callers must not share
    snapshot dicts across requests. ``hasTokenPage`` is camelCase for the
    Paytaca client API, unlike the snake_case ``is_nft``/``nft_type`` fields.
    """
    nft_type_key_exists = False
    
    nft_type = 'sequential'
    if identity_snapshot.get('token', {}).get('nfts', {}).get('parse', {}).get('bytecode'):
        nft_type = 'parsable'
        
    if nft_type_key:
        nfts = identity_snapshot.get('token', {}).get('nfts')
        if nfts:
            if nft_type_key == 'empty' or nft_type_key == 'none':
                nft_type_key = ''
            nft_type_details = (nfts.get('parse') or {}).get('types' or {}).get(nft_type_key)
            if nft_type_details: 
                nft_type_key_exists = True
                identity_snapshot['type_metadata'] = nfts['parse']['types'][nft_type_key]

                # NOTE: This is a temporary fix for NFTs that do not have `image` field under `uris`
                # The `image` field is needed by Paytaca to display NFTs propery in the wallet
                type_uris = identity_snapshot['type_metadata'].get('uris')
                if type_uris and 'asset' in type_uris.keys()  and 'image' not in type_uris.keys():
                    asset_uri = identity_snapshot['type_metadata']['uris']['asset']
                    asset_uri_ext = asset_uri.split('.')[-1].lower()
                    if asset_uri_ext in ['jpg', 'png', 'gif', 'svg']:
                        identity_snapshot['type_metadata']['uris']['image'] = asset_uri

                # For some collections that only specified an icon but not an image
                if type_uris and 'icon' in type_uris.keys()  and 'image' not in type_uris.keys():
                    identity_snapshot['type_metadata']['uris']['image'] = identity_snapshot['type_metadata']['uris']['icon']
            
    if identity_snapshot.get('token') and identity_snapshot['token'].get('nfts') and nft_type == 'sequential':
        identity_snapshot['token'].pop('nfts')

    if identity_snapshot.get('_meta'):
        identity_snapshot.pop('_meta')

    if identity_snapshot:
        # Precomputed at parse/read time and stored with the cached payload:
        # clients only need a boolean, not the extension object itself.
        extensions = identity_snapshot.get('extensions')
        identity_snapshot['hasTokenPage'] = bool(
            isinstance(extensions, dict) and extensions.get('token-page')
        )
        identity_snapshot['is_nft'] = is_nft
        identity_snapshot['nft_type'] = nft_type
    
    return (identity_snapshot, nft_type_key_exists)



@dataclass
class DecodedBcmrOpReturn:
    """Decoded CHIP-BCMR publication OP_RETURN data."""
    content_hash: str
    uris: list[str]


def _is_bcmr_protocol_token(token: str) -> bool:
    """
    Check if the first push token represents 'BCMR'.

    Bitcoin RPC ASM outputs 4-byte pushes as little-endian signed integers
    ('1380795202') or occasionally as hex ('42434d52'). The signed integer
    handling is intentional: BCHN renders 4-byte pushes as signed values.
    """
    normalized = token.lower()
    if normalized in ("42434d52", "0x42434d52"):
        return True
    try:
        # 1380795202 -> 0x524d4342 -> little-endian bytes b'BCMR'
        val = int(token)
        return val.to_bytes(4, "little", signed=True) == b"BCMR"
    except (ValueError, OverflowError):
        return False


def _decode_hash_push(payload: bytes) -> Optional[str]:
    """Return a publication hash as lowercase hex, or ``None`` if malformed.

    CHIP-BCMR encodes the hash as a 32-byte push. Older publications pushed
    the hash as 64 ASCII hex characters, so those are accepted too.
    """
    if len(payload) == 32:
        return payload.hex()
    if len(payload) == 64:
        try:
            decoded = payload.decode("ascii")
        except UnicodeDecodeError:
            return None
        if all(char in "0123456789abcdefABCDEF" for char in decoded):
            return decoded.lower()
    return None


def decode_bcmr_op_return_asm(asm: str) -> Optional[DecodedBcmrOpReturn]:
    """
    Decode a CHIP-BCMR publication from Bitcoin RPC scriptPubKey.asm format.

    The expected shape is ``OP_RETURN <BCMR> <hash> [<uri> ...]``. URIs are
    optional, so a hash-only output has an empty ``uris`` list.
    """
    tokens = asm.strip().split()
    if len(tokens) < 3 or tokens[0] != "OP_RETURN":
        return None

    if not _is_bcmr_protocol_token(tokens[1]):
        return None

    try:
        payload_bytes = bytes.fromhex(tokens[2])
    except ValueError:
        return None

    content_hash = _decode_hash_push(payload_bytes)
    if content_hash is None:
        return None

    uris: list[str] = []
    for uri_hex in tokens[3:]:
        try:
            uri_bytes = bytes.fromhex(uri_hex)
        except ValueError:
            continue
        uris.append(uri_bytes.decode("utf-8", errors="replace"))

    return DecodedBcmrOpReturn(content_hash=content_hash, uris=uris)
