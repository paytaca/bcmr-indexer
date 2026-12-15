
import json
from typing import Dict
from dateutil.parser import parse as parse_datetime
from jsonschema import validate
from django.conf import settings
class BitcoinCashMetadataRegistry:
  @staticmethod
  def _latest_timestamp(history):
    """Return the most recent identity revision, not the last inserted key.

    BCMR histories are keyed by ISO timestamps but JSON object order is not
    chronological, so insertion order can select an older revision and miss
    metadata added later (for example a ``token-page`` extension).
    """
    try:
      return max(history.keys(), key=parse_datetime)
    except (TypeError, ValueError):
      return list(history.keys())[-1]

  def __init__(self, contents:Dict) -> None:
    self.contents = contents
    self._schema = contents.get('schema')
    self.version = contents.get('version')
    self.latestRevision = contents.get('latestRevision')
    self.registryIdentity = contents.get('registryIdentity')
    self.identities = contents.get('identities')
    self.tags = contents.get('tags')
    self.defaultChain = contents.get('defaultChain')
    self.chains = contents.get('chains')
    self.license = contents.get('license')
    self.extensions = contents.get('extensions')
    self.authchainIdentity = contents.get('authchainIdentity')

  def get_identity_history_timestamp(self):
    return self._latest_timestamp(self.identities[self.registryIdentity])

  def get_identity_snapshot(self):
    # onchain registry 
    if self.registryIdentity and type(self.registryIdentity) == str:
      if self.identities:
        return self.identities.get(self.registryIdentity).get(self.get_identity_history_timestamp())
    else:
      # exceptions for bcmr registryIdentiy = OffChainRegistryIdentity 
      # but the value of identities is set
      # like bitcats and cashninjas
      if len(self.identities.keys()) > 0:
        authbase = list(self.identities.keys())
        if authbase:
          authbase = authbase[0]
          identity_history_timestamp = self._latest_timestamp(self.identities[authbase])
          return self.identities.get(authbase).get(identity_history_timestamp)

      self.registryIdentity

  def get_uris(self):
    if self.get_identity_snapshot():
      return self.get_identity_snapshot().get('uris')

  def get_icon_uri(self):
    try:
      return self.get_uris().get('icon')
    except AttributeError:
      pass
    
  def get_token(self):
    if self.get_identity_snapshot():
      return self.get_identity_snapshot().get('token')
    
  def get_symbol(self):
    if self.get_token():
      return self.get_token().get('symbol')
    
  def get_nft(self, commitment):
    try:
      return self.get_token().get('nfts').get('parse').get('types').get(commitment)
    except AttributeError:
      pass

  def validate(self):
    BitcoinCashMetadataRegistry.validate_contents(self.contents)

  @staticmethod
  def validate_contents(contents):
    
    with open(f'{settings.BASE_DIR}/bcmr_main/app/bcmr-schema-v2.json', 'r') as bcmr_schema_file:
      bcmr_schema = json.load(bcmr_schema_file)
      validate(instance=json.loads(contents) if type(contents) == str else contents, schema=bcmr_schema)

  @staticmethod
  def get_token_categories(contents):
    """
    Returns all the token categories on the registry
    return: 
    """

    BitcoinCashMetadataRegistry.validate_contents(contents)

    registry = json.loads(contents) if type(contents) == str else contents
    
    token_categories = []
    identities = list(registry.get('identities').keys())
    for identity in identities:
      identity_histories = registry['identities'][identity].keys()
      for timestamp in identity_histories:
        token_categories.append(registry['identities'][identity][timestamp]['token'].get('category'))
    return token_categories


    