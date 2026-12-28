# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Token metadata responses (`GET /api/tokens/<category-id>/` and
  `GET /api/tokens/<category-id>/<type_key>/`) include `hasTokenPage`, true when
  the token's latest published BCMR identity revision carries the `token-page`
  extension. The boolean is materialized once with the cached payload; the token
  metadata cache namespace is versioned (`metadata:token:v2:`) so payloads cached
  by an older deployment cannot hide the new field.

### Fixed
- **BCHN node outages no longer stall or crash the indexer.** RPC calls use a 5s
  connect timeout (`BCHN_RPC_CONNECT_TIMEOUT`); the first connection-level failure
  opens a process-wide circuit breaker (`BCHN_RPC_COOLDOWN`, default 15s) so queued
  work fails fast instead of each task burning a read timeout, and the outage is
  logged once per transition rather than once per cooldown lapse. The block scanner,
  mempool listener, rescan command and date-backfill tasks pause through an outage
  instead of exiting.
- **A silent ZMQ subscription is now reported.** The mempool listener polls through a
  monitor socket, so a blocked or disabled ZMQ port logs a connection error instead
  of looking identical to an idle mempool.
- **Served BCMR contents are verified against the on-chain hash.** The hash is
  computed over the downloaded bytes, and a format-valid file that does not match
  the OP_RETURN commitment no longer replaces verified registry contents;
  `allow_hash_mismatch` remains the explicit per-registry override. Both OP_RETURN
  encodings (CHIP-BCMR 32-byte push and the older 64-char hex push) are decoded by
  `decode_bcmr_op_return_asm`.
- **The block scanner no longer crashes on a node outage.** The
  `BCHNUnavailable` import that the outage handler references was missing, so the
  first RPC outage raised `NameError`, exit-looping until supervisord marked the
  scanner `FATAL` and indexing stalled.
- **Redis clients all authenticate consistently.** The mainnet/chipnet Redis
  services now enforce the configured password (`--requirepass`), and every cache
  client (token/registry caches, signals, and CTS caches) uses the single
  settings-configured `REDISKV` client instead of ad-hoc unauthenticated pools.
  This restores Celery workers, the beat scheduler, and token/CTS cache reads.
- **CTS metadata caches are invalidated with registry and token caches.** The
  `clear_cache` management command and the registry post-save signal now delete
  the `identitysnapshot:`, `tokencategorymetadata:` and `nftmetadata:` keys that
  share the authenticated Redis database, so registry updates cannot serve
  stale CTS metadata.
- **IPFS metadata publications published with base64url CIDs are now indexed.**
  CIDv1 `u...` CIDs are normalized to the equivalent base32 form before gateway
  requests, Pinata failures fall back to public IPFS gateways, and HTTP retries
  are limited to 429/5xx responses so gateway errors are recorded instead of
  becoming an inaccessible registry with no status code.

## [0.1.0] - 2026-01-31
Initial public release of the **BCMR Indexer**: a Django-based indexer + API for Bitcoin Cash Metadata Registry (BCMR) data and CashTokens registry/identity snapshots.

### Added
- **On-chain ingestion**
  - Block scanner management command to index transactions from the CashTokens activation height (network-aware).
  - ZMQ mempool listener management command to process unconfirmed transactions in near real-time.
- **BCMR + registry processing**
  - Parsing of BCMR OP_RETURN payloads during transaction processing.
  - Authbase / identity-output tracking used to build token authchains and associate registries with token categories.
  - Background tasks to resolve/generate token metadata from registry contents.
  - Periodic task to re-check and backfill missing block/time fields for unconfirmed transactions once confirmed.
- **HTTP API (Django REST Framework)**
  - Token metadata endpoints:
    - `GET /api/tokens/<category-id>/`
    - `GET /api/tokens/<category-id>/<type_key>/`
    - `GET /api/tokens/<category-id>/icon-symbol`
  - Registry endpoints:
    - `GET /api/registries/<category-id>/latest/`
    - `GET /api/registries/<txid>:<vout>/` (TXO-based registry lookup)
  - BCMR convenience endpoints:
    - `GET /api/bcmr/<category-id>/`
    - `GET /api/bcmr/<category-id>/token/`
    - `GET /api/bcmr/<category-id>/token/nfts/<commitment>/`
    - `GET /api/bcmr/<category-id>/uris/`
    - `GET /api/bcmr/<category-id>/uris/icon`
    - `GET /api/bcmr/<category-id>/uris/published-url`
    - `POST /api/bcmr/<category-id>/reindex/` (trigger reindexing)
  - Authchain endpoint:
    - `GET /api/authchain/<category-id>/head/`
  - Identity snapshot + CashTokens endpoints:
    - `GET /api/registry/<category-id>/identity-snapshot/`
    - `GET /api/registry/<category-id>/identity-snapshot/token-category/`
    - `GET /api/registry/<category-id>/identity-snapshot/token-category/nfts/`
    - `GET /api/registry/<category-id>/identity-snapshot/token-category/nfts/parse/bytecode/`
    - `GET /api/registry/<category-id>/identity-snapshot/token-category/nfts/parse/types/`
    - `GET /api/registry/<category-id>/identity-snapshot/token-category/nfts/parse/types/<commitment>/`
    - `GET /api/cashtokens/`
    - `GET /api/cashtokens/<category-id>/`
    - `GET /api/cashtokens/<category-id>/<token_type>/`
    - `GET /api/cashtokens/<category-id>/<token_type>/<commitment>/`
  - Status endpoint:
    - `GET /api/status/latest-block/`
- **Caching + operations**
  - Redis-backed caching for registry/token metadata responses, including utilities to clear caches by token category.
  - Docker Compose stack for local deployment (Django backend + Postgres + Redis).

[0.1.0]: https://github.com/paytaca/bcmr-indexer/releases/tag/v0.1.0
