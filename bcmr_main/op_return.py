from bcmr_main.utils import *
from bcmr_main.utils import decode_bcmr_op_return_asm, download_url, normalize_bcmr_url
from django.db import transaction
from bcmr_main.models import (
    Registry
)
from bcmr_main.app.BitcoinCashMetadataRegistry import BitcoinCashMetadataRegistry
from jsonschema import ValidationError
from json.decoder import JSONDecodeError
from urllib.parse import urlparse
import hashlib
import logging
import json

LOGGER = logging.getLogger(__name__)

# Fields compared to decide whether a registry row actually needs saving.
# Watched registries are re-checked every 20 seconds; writing unchanged rows
# fires post_save signals which invalidate caches and rewrite the row forever.
_COMPARED_FIELDS = (
    'date_created',
    'op_return',
    'bcmr_url',
    'contents',
    'validity_checks',
    'bcmr_request_status',
)


def log_bcmr_hash_mismatch(txid, on_chain_hash, file_hash):
    LOGGER.error(
        'BCMR hash mismatch for txid %s: the OP_RETURN commits to %s but the '
        'published file hashes to %s. Keeping the last verified contents; the '
        'publisher has to republish with a new OP_RETURN.',
        txid, on_chain_hash or '<undecodable>', file_hash
    )


def _save_if_changed(registry_obj, original):
    changed = any(
        getattr(registry_obj, field) != original[field]
        for field in _COMPARED_FIELDS
    )
    if not changed:
        return False

    registry_obj.save()
    return True


def process_op_return(
    txid,
    index,
    op_return,
    publisher,
    date
):
    with transaction.atomic():
        decoded = decode_bcmr_op_return_asm(op_return)
        if not decoded:
            LOGGER.error('Undecodable BCMR OP_RETURN for txid %s: %s', txid, op_return)
            return False, ''

        # Normalized lowercase hex for both publication formats: the CHIP-BCMR
        # 32-byte push and the older 64-ASCII-character hex push.
        on_chain_hash = decoded.content_hash
        decoded_bcmr_url = normalize_bcmr_url(decoded.uris[0]) if decoded.uris else ''

        registry_obj, _ = Registry.objects.get_or_create(
            txid=txid,
            index=index,
            publisher=publisher
        )

        original = {field: getattr(registry_obj, field) for field in _COMPARED_FIELDS}

        validity_checks = {
            'bcmr_file_accessible': None,
            'bcmr_hash_match': None,
            'identities_match': None
        }

        parsed_url = urlparse(decoded_bcmr_url)
        if parsed_url.scheme == 'https' and parsed_url.path == '':
            if 'ipfs.nftstorage.link' not in decoded_bcmr_url:
                decoded_bcmr_url = decoded_bcmr_url.rstrip('/') + '/.well-known/bitcoin-cash-metadata-registry.json'

        registry_obj.date_created = date
        registry_obj.op_return = op_return
        registry_obj.bcmr_url = decoded_bcmr_url
        registry_obj.validity_checks = validity_checks

        LOGGER.info(f'--URL: {decoded_bcmr_url}')

        response = download_url(decoded_bcmr_url)
        if not response:
            validity_checks['bcmr_file_accessible'] = False
            registry_obj.validity_checks = validity_checks
            _save_if_changed(registry_obj, original)

            return False, decoded_bcmr_url

        status_code = response.status_code

        registry_obj.bcmr_request_status = status_code

        validity_checks['bcmr_file_accessible'] = status_code == 200
        if status_code == 200:
            # Hash the bytes we actually received: re-encoding a decoded body
            # would hash something other than what the publisher served.
            file_hash = hashlib.sha256(response.content).hexdigest()
            hash_matched = file_hash == on_chain_hash
            validity_checks['bcmr_hash_match'] = hash_matched

            try:
                BitcoinCashMetadataRegistry.validate_contents(response.text)
                validity_checks['bcmr_format_valid'] = True
            except (JSONDecodeError, ValidationError):
                validity_checks['bcmr_format_valid'] = False

            if hash_matched:
                proceed = validity_checks['bcmr_format_valid']
            elif registry_obj.allow_hash_mismatch:
                # Explicit per-registry override set by an operator.
                validity_checks['hash_mismatch_allowed'] = True
                proceed = validity_checks['bcmr_format_valid']
                LOGGER.warning(
                    'Accepting unverified BCMR contents for registry ID # %s '
                    '(allow_hash_mismatch is set).',
                    registry_obj.id
                )
            else:
                # A well-formed document is not a valid publication: the
                # on-chain hash is the only proof the content is the one the
                # publisher committed to. Never adopt unverified contents.
                proceed = False
                previously_mismatched = (
                    (original['validity_checks'] or {}).get('bcmr_hash_match') is False
                )
                if previously_mismatched:
                    # Still the same unrepublished edit: the row is unchanged,
                    # so an ERROR per 20s poll is pure noise.
                    LOGGER.info(
                        'BCMR hash still mismatched for registry ID # %s '
                        '(published %s, served %s); contents left unchanged.',
                        registry_obj.id, on_chain_hash, file_hash
                    )
                else:
                    log_bcmr_hash_mismatch(txid, on_chain_hash, file_hash)

            if proceed:
                try:
                    new_contents = json.loads(response.text)
                    if new_contents == registry_obj.contents:
                        LOGGER.info(
                            f'No changes for registry ID # {registry_obj.id}'
                        )
                    else:
                        LOGGER.info(
                            f'Saving content for registry ID # {registry_obj.id}'
                        )
                        registry_obj.contents = new_contents
                except json.decoder.JSONDecodeError:
                    pass
        else:
            LOGGER.info(f'Something\'s wrong in fetching BCMR --- {decoded_bcmr_url} - {status_code}')

        registry_obj.validity_checks = validity_checks
        _save_if_changed(registry_obj, original)

    return validity_checks, decoded_bcmr_url
