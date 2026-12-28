from unittest import mock

import fnmatch
import json
import logging
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory
from bcmr_main import op_return
from bcmr_main.app.BitcoinCashMetadataRegistry import BitcoinCashMetadataRegistry
from bcmr_main.op_return import process_op_return
from bcmr_main.utils import (
    get_latest_registry_for_category,
    latest_identity_snapshot,
    timestamp_to_date,
    token_metadata_cache_key,
    transform_to_paytaca_expected_format,
)
from bcmr_main.models import IdentityOutput, Registry, Token
from bcmr_main.tasks import update_registry_and_nft_cache
from bcmr_main.views.token_view import TokenView


VALID_OP_RETURNS = [
    # BitCats BCMR
    (
        '3ed294f4894f159125a87a6e6681f0dd71d3b2f51c275a15b502138aba3399c8',
        'OP_RETURN 1380795202 65353166303362396131373738636536373032616365323437393230313231646361303730653365356166643066333062356530383961306363376330303635 697066732e7061742e6d6e2f697066732f516d5155765a675763737231535755426f7a78537066704257646f4a376259764474566e35556233705447784455',
        1685966924,
        'https://ipfs.pat.mn/ipfs/QmQUvZgWcsr1SWUBozxSpfpBWdoJ7bYvDtVn5Ub3pTGxDU'
    ),
    # Fallout token BCMR
    (
        '2edbe1d87de2a93f26cf4764342f67b0fdba51f05ae3cc067c1ac3746454afcb',
        'OP_RETURN 1380795202 a8dd9f3f77efec7d4c159cbd28f6181e704dd0c298baea0cc3488cd1a176dc91 63332d736f66742e636f6d2f746f6b656e732f66616c6c6f75745f636f696e2e6a736f6e',
        1684157526,
        'https://c3-soft.com/tokens/fallout_coin.json'
    )
]


@pytest.mark.django_db
class TestOpReturnValidation:

    @pytest.mark.parametrize("txid, op_return, date, bcmr_url", VALID_OP_RETURNS)
    def test_op_return_validation(self, txid, op_return, date, bcmr_url):
        date = timestamp_to_date(date)

        # Check if registry table is empty
        registries = Registry.objects.all()
        assert registries.count() == 0

        # Check if the BCMR is found valid
        validity_checks, decoded_bcmr_url = process_op_return(
            txid,
            0,
            op_return,
            None,
            date
        )
        assert validity_checks['bcmr_hash_match'], decoded_bcmr_url == bcmr_url

        # Check if the record for this BCMR is saved in the registry table
        registries = Registry.objects.all()
        assert registries.count() == 1

        registry = registries.first()
        assert registry.txid == txid
        assert registry.op_return == op_return
        assert registry.bcmr_url == bcmr_url


@pytest.mark.django_db
class TestWatchedRegistryIdempotency:
    """`watch_registry_changes` re-runs every 20s, so an unchanged registry must
    not be written again: each save fires post_save signals that invalidate
    caches and rewrite the row, forever."""

    TXID, OP_RETURN, DATE, _URL = VALID_OP_RETURNS[0]

    def _seed(self):
        return process_op_return(
            self.TXID, 0, self.OP_RETURN, None, timestamp_to_date(self.DATE)
        )

    def test_second_pass_does_not_write_an_unchanged_registry(self):
        self._seed()
        registry = Registry.objects.get()
        original_save = Registry.save
        saved = []

        def counting_save(instance, *args, **kwargs):
            saved.append(instance.pk)
            return original_save(instance, *args, **kwargs)

        with mock.patch.object(Registry, 'save', counting_save):
            validity_checks, url = process_op_return(
                self.TXID, 0, self.OP_RETURN, None, timestamp_to_date(self.DATE)
            )

        assert validity_checks['bcmr_hash_match'] is True
        assert saved == [], "unchanged registry was written %s time(s)" % len(saved)
        assert Registry.objects.get().contents == registry.contents

    def test_changed_contents_are_still_saved_with_allow_hash_mismatch(self):
        """An operator can adopt a republished file by setting the override.

        A plain hash mismatch must not do this (see the mismatch test below);
        `allow_hash_mismatch` is the explicit escape hatch.
        """
        self._seed()
        before = Registry.objects.get().contents
        Registry.objects.update(allow_hash_mismatch=True)

        class FakeResponse:
            status_code = 200
            text = '{"registry_version": 2, "name": "changed"}'
            content = b'{"registry_version": 2, "name": "changed"}'

        with mock.patch.object(op_return, 'download_url', return_value=FakeResponse()), \
             mock.patch.object(
                 op_return.BitcoinCashMetadataRegistry, 'validate_contents'
             ):
            validity_checks, _url = process_op_return(
                self.TXID, 0, self.OP_RETURN, None, timestamp_to_date(self.DATE)
            )

        assert validity_checks['hash_mismatch_allowed'] is True
        after = Registry.objects.get().contents
        assert after != before
        assert after == {'registry_version': 2, 'name': 'changed'}

    def test_hash_mismatch_keeps_verified_contents_and_logs_once(self, caplog):
        """Republishing must not silently override verified contents.

        The on-chain hash is the only proof the served file is the published
        one. A publisher who edited the file in place produces a format-valid
        document that fails the hash; adopting it would let anyone who controls
        the hosting URL rewrite the registry.
        """
        self._seed()
        verified = Registry.objects.get().contents

        class TamperedResponse:
            status_code = 200
            text = '{"registry_version": 2, "name": "tampered"}'
            content = b'{"registry_version": 2, "name": "tampered"}'

        with caplog.at_level(logging.ERROR, logger='bcmr_main.op_return'):
            with mock.patch.object(
                op_return, 'download_url', return_value=TamperedResponse()
            ):
                validity_checks, _url = process_op_return(
                    self.TXID, 0, self.OP_RETURN, None, timestamp_to_date(self.DATE)
                )

        assert validity_checks['bcmr_hash_match'] is False
        assert Registry.objects.get().contents == verified
        assert any('hash mismatch' in record.getMessage().lower()
                   for record in caplog.records if record.levelno == logging.ERROR)

        # The registry is polled every 20s: repeating the same ERROR forever
        # buries real failures. Only the transition deserves one.
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger='bcmr_main.op_return'):
            with mock.patch.object(
                op_return, 'download_url', return_value=TamperedResponse()
            ):
                process_op_return(
                    self.TXID, 0, self.OP_RETURN, None, timestamp_to_date(self.DATE)
                )

        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
        assert Registry.objects.get().contents == verified


class TestTokenPageExtensionPreservation:
    """A newer `token-page` extension must survive validation, snapshot
    selection, and the newest-registry lookup used by the token and registry
    APIs, and the token API must expose it as a precomputed `hasTokenPage`."""

    CATEGORY = 'a' * 64
    OLD = '2024-01-01T00:00:00Z'
    NEW = '2024-02-01T00:00:00Z'

    def _snapshot(self, with_token_page):
        snapshot = {
            'name': 'Token Page Test',
            'token': {'category': self.CATEGORY, 'symbol': 'TPT', 'decimals': 0},
        }
        if with_token_page:
            snapshot['extensions'] = {
                'token-page': {
                    'version': '0.1.0',
                    'dataSource': 'https://example.com/token.json',
                    'dataTypes': '{"type":"object"}',
                    'markUp': '# Token Page',
                }
            }
        return snapshot

    def _contents(self, snapshots, latest_revision):
        return {
            '$schema': 'https://cashtokens.org/bcmr-v2.schema.json',
            'version': {'major': 0, 'minor': 0, 'patch': 0},
            'latestRevision': latest_revision,
            'registryIdentity': self.CATEGORY,
            'identities': {self.CATEGORY: snapshots},
        }

    def test_extension_survives_validation_and_snapshot_selection(self):
        # Newer revision is inserted first: object insertion order would pick
        # the older, extension-less revision.
        contents = self._contents(
            {
                self.NEW: self._snapshot(with_token_page=True),
                self.OLD: self._snapshot(with_token_page=False),
            },
            self.NEW,
        )

        BitcoinCashMetadataRegistry.validate_contents(contents)
        registry = BitcoinCashMetadataRegistry(contents)

        snapshot = registry.get_identity_snapshot()
        assert snapshot['extensions']['token-page']['version'] == '0.1.0'

    @pytest.mark.django_db
    def test_api_lookup_prefers_publication_time_over_publisher_id(self):
        low_publisher = IdentityOutput.objects.create(
            txid='1' * 64, identities=[self.CATEGORY],
        )
        high_publisher = IdentityOutput.objects.create(
            txid='2' * 64, identities=[self.CATEGORY],
        )

        old_registry = Registry.objects.create(
            txid='3' * 64,
            index=0,
            publisher=high_publisher,
            contents=self._contents(
                {self.OLD: self._snapshot(with_token_page=False)}, self.OLD,
            ),
            date_created=timezone.now() - timedelta(days=1),
        )
        new_registry = Registry.objects.create(
            txid='4' * 64,
            index=0,
            publisher=low_publisher,
            contents=self._contents(
                {self.NEW: self._snapshot(with_token_page=True)}, self.NEW,
            ),
            date_created=timezone.now(),
        )

        # The newer publication has the lower publisher id.
        assert old_registry.publisher_id > new_registry.publisher_id

        latest = get_latest_registry_for_category(self.CATEGORY)
        assert latest.id == new_registry.id
        assert latest.contents['identities'][self.CATEGORY][self.NEW]['extensions']['token-page']

    def test_transform_materializes_has_token_page(self):
        snapshot = self._snapshot(with_token_page=True)

        response, _ = transform_to_paytaca_expected_format(snapshot, '', False)

        assert response['hasTokenPage'] is True

    def test_transform_reports_missing_token_page(self):
        snapshot = self._snapshot(with_token_page=False)

        response, _ = transform_to_paytaca_expected_format(snapshot, '', False)

        assert response['hasTokenPage'] is False

    def test_transform_treats_empty_token_page_extension_as_absent(self):
        snapshot = self._snapshot(with_token_page=False)
        snapshot['extensions'] = {'token-page': {}}

        response, _ = transform_to_paytaca_expected_format(snapshot, '', False)

        assert response['hasTokenPage'] is False


class _RecordingRedis:
    """In-memory stand-in for the metadata payload cache."""

    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def keys(self, pattern='*'):
        return [key for key in self.store if fnmatch.fnmatchcase(key, pattern)]

    def delete(self, *keys):
        removed = 0
        for key in keys:
            if self.store.pop(key, None) is not None:
                removed += 1
        return removed


@pytest.mark.django_db
class TestTokenEndpointHasTokenPage:
    CATEGORY = 'a' * 64
    REVISION = '2024-02-01T00:00:00Z'

    def _registry(self, with_token_page):
        snapshot = {
            'name': 'Token Page API Test',
            'token': {'category': self.CATEGORY, 'symbol': 'TPT', 'decimals': 0},
        }
        if with_token_page:
            snapshot['extensions'] = {
                'token-page': {
                    'version': '0.1.0',
                    'dataSource': 'https://example.com/token.json',
                    'dataTypes': '{"type":"object"}',
                    'markUp': '# Token Page',
                }
            }
        publisher = IdentityOutput.objects.create(
            txid='1' * 64, identities=[self.CATEGORY],
        )
        return Registry.objects.create(
            txid='3' * 64,
            index=0,
            publisher=publisher,
            contents={
                '$schema': 'https://cashtokens.org/bcmr-v2.schema.json',
                'version': {'major': 0, 'minor': 0, 'patch': 0},
                'latestRevision': self.REVISION,
                'registryIdentity': self.CATEGORY,
                'identities': {self.CATEGORY: {self.REVISION: snapshot}},
            },
            date_created=timezone.now(),
        )

    def _get(self, cache, with_token_page):
        with mock.patch('bcmr_main.signals.get_redis_client', return_value=cache), \
                mock.patch('bcmr_main.views.token_view.get_redis_client', return_value=cache):
            self._registry(with_token_page)
            Token.objects.create(category=self.CATEGORY, is_nft=False)
            request = APIRequestFactory().get(f'/api/tokens/{self.CATEGORY}/')
            response = TokenView.as_view()(request, category=self.CATEGORY)
        return json.loads(response.content)

    def test_response_reports_token_page(self):
        cache = _RecordingRedis()

        payload = self._get(cache, with_token_page=True)

        assert payload['hasTokenPage'] is True
        # Precomputed into the cached payload, not recomputed by each request.
        cached = json.loads(cache.store[token_metadata_cache_key(self.CATEGORY)])
        assert cached['hasTokenPage'] is True

    def test_response_reports_no_token_page(self):
        payload = self._get(_RecordingRedis(), with_token_page=False)

        assert payload['hasTokenPage'] is False


class TestLatestIdentitySnapshot:
    OLD = '2024-01-01T00:00:00Z'
    NEW = '2024-02-01T00:00:00Z'

    def test_picks_latest_timestamp_regardless_of_insertion_order(self):
        snapshots = {'new': 1, 'old': 0}
        history = {self.NEW: snapshots['new'], self.OLD: snapshots['old']}
        assert latest_identity_snapshot(history) == 1

    def test_handles_list_format(self):
        assert latest_identity_snapshot([{'name': 'only'}]) == {'name': 'only'}
        assert latest_identity_snapshot([]) is None

    def test_empty_or_unparseable_history(self):
        assert latest_identity_snapshot({}) is None
        assert latest_identity_snapshot({'not-a-date': 'fallback'}) == 'fallback'


@pytest.mark.django_db
class TestBackgroundRefresh:
    CATEGORY = 'b' * 64
    REVISION = '2024-02-01T00:00:00Z'

    def _create_registry(self, identity_snapshots):
        publisher = IdentityOutput.objects.create(
            txid='1' * 64, identities=[self.CATEGORY],
        )
        contents = {
            '$schema': 'https://cashtokens.org/bcmr-v2.schema.json',
            'version': {'major': 0, 'minor': 0, 'patch': 0},
            'latestRevision': self.REVISION,
            'registryIdentity': self.CATEGORY,
            'identities': {self.CATEGORY: identity_snapshots},
        }
        # The post_save clear_cache signal expects the standard dict shape, so
        # legacy list-format contents are written after creation.
        registry = Registry.objects.create(
            txid='3' * 64,
            index=0,
            publisher=publisher,
            contents={
                **contents,
                'identities': {
                    self.CATEGORY: {self.REVISION: self._snapshot('Initial')},
                },
            },
            date_created=timezone.now(),
        )
        Registry.objects.filter(pk=registry.pk).update(contents=contents)

    def _snapshot(self, name):
        return {
            'name': name,
            'token': {
                'category': self.CATEGORY,
                'symbol': 'RFT',
                'decimals': 0,
            },
        }

    def test_refresh_preserves_token_is_nft(self):
        cache = _RecordingRedis()
        # Registry post_save signal and the task resolve Redis independently.
        with mock.patch('bcmr_main.signals.get_redis_client', return_value=cache), \
                mock.patch('bcmr_main.tasks.get_redis_client', return_value=cache):
            self._create_registry({self.REVISION: self._snapshot('Refresh Test')})
            Token.objects.create(category=self.CATEGORY, is_nft=False)
            update_registry_and_nft_cache(self.CATEGORY, '')

        cached = json.loads(cache.store[token_metadata_cache_key(self.CATEGORY)])
        assert cached['is_nft'] is False

    def test_refresh_handles_list_format_snapshots(self):
        cache = _RecordingRedis()
        with mock.patch('bcmr_main.signals.get_redis_client', return_value=cache), \
                mock.patch('bcmr_main.tasks.get_redis_client', return_value=cache):
            self._create_registry([self._snapshot('List Format')])
            Token.objects.create(category=self.CATEGORY, is_nft=False)
            update_registry_and_nft_cache(self.CATEGORY, '')

        cached = json.loads(cache.store[token_metadata_cache_key(self.CATEGORY)])
        assert cached['name'] == 'List Format'
