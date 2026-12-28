from unittest import mock

import pytest
from django.test import override_settings

from bcmr_main import utils


BASE64URL_CID = 'uAVUSIHNU0KpdDZWmpnalVP0Ce3ZZNAbrFqk_zKkoj3n9ynCW'
BASE32_CID = 'bafkreidtktikuxinswtkm5vfkt6qe63wle2an2ywve74zkjir5473stqsy'


class FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


def test_normalize_ipfs_cid_converts_base64url_to_base32():
    assert utils.normalize_ipfs_cid(BASE64URL_CID) == BASE32_CID


@pytest.mark.parametrize('cid', [
    BASE32_CID,
    'QmQUvZgWcsr1SWUBozxSpfpBWdoJ7bYvDtVn5Ub3pTGxDU',
    'u***',
    'uAgA',  # base64url, but not CIDv1
    BASE64URL_CID + '/path',
])
def test_normalize_ipfs_cid_leaves_other_values_alone(cid):
    assert utils.normalize_ipfs_cid(cid) == cid


@override_settings(PINATA_GATEWAY_TOKEN='token')
def test_download_url_normalizes_cid_and_falls_back_after_pinata_rejection():
    responses = [FakeResponse(400), FakeResponse(200)]
    with mock.patch.object(utils, '_request_url', side_effect=responses) as request:
        response = utils.download_url(f'ipfs://{BASE64URL_CID}')

    assert response.status_code == 200
    assert [call.args[0] for call in request.call_args_list] == [
        f'https://ipfs.paytaca.com/ipfs/{BASE32_CID}?pinataGatewayToken=token',
        f'https://w3s.link/ipfs/{BASE32_CID}',
    ]


@override_settings(PINATA_GATEWAY_TOKEN='token')
def test_download_url_keeps_http_failure_status_when_all_gateways_fail():
    responses = [FakeResponse(400), None, FakeResponse(502), None]
    with mock.patch.object(utils, '_request_url', side_effect=responses) as request:
        response = utils.download_url(f'ipfs://{BASE64URL_CID}')

    assert response.status_code == 502
    assert request.call_count == 4


def test_request_url_retries_only_transient_status_codes():
    session = mock.Mock()
    session.get.return_value = FakeResponse(400)
    with mock.patch.object(utils.requests, 'Session', return_value=session):
        response = utils._request_url('https://example.com')

    assert response.status_code == 400
    adapter = session.mount.call_args.args[1]
    assert set(adapter.max_retries.status_forcelist) == {429, 500, 502, 503, 504}
