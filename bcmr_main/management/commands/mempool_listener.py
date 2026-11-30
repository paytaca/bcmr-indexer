#!/usr/bin/env python2
# Copyright (c) 2014-2016 The Bitcoin Core developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.

from django.core.management.base import BaseCommand
from bcmr_main.tasks import process_tx
from bitcash import transaction
from bcmr_main.bchn import BCHN, BCHNUnavailable
from django.conf import settings
import logging
import time
import zmq
import zmq.utils.monitor

LOGGER = logging.getLogger(__name__)

# Delay between reconnect attempts when the ZMQ socket dies.
RECONNECT_DELAY = 5

# A silent ZMQ subscription looks identical to an idle mempool: pyzmq retries
# the TCP connection in the background, so recv() just blocks forever. Wait up
# to this long for a message before checking whether the socket is connected,
# so a blocked ZMQ port gets reported instead of idling silently.
POLL_INTERVAL = 30000  # ms


class ZMQHandler():

    def __init__(self):
        self.url = f"tcp://{settings.BCHN_HOST}:{settings.BCHN_ZMQ_PORT}"
        self.zmqContext = zmq.Context()
        self.zmqSubSocket = None
        self.zmqMonitor = None

    def connect(self):
        if self.zmqSubSocket is not None:
            try:
                self.zmqSubSocket.close(linger=0)
            except Exception:
                pass
            try:
                self.zmqMonitor.close(linger=0)
            except Exception:
                pass

        self.zmqSubSocket = self.zmqContext.socket(zmq.SUB)
        self.zmqSubSocket.setsockopt_string(zmq.SUBSCRIBE, "rawtx")
        self.zmqSubSocket.setsockopt(zmq.TCP_KEEPALIVE, 1)
        self.zmqSubSocket.setsockopt(zmq.TCP_KEEPALIVE_CNT, 10)
        self.zmqSubSocket.setsockopt(zmq.TCP_KEEPALIVE_IDLE, 1)
        self.zmqSubSocket.setsockopt(zmq.TCP_KEEPALIVE_INTVL, 1)
        # Ask libzmq to narrate its connection lifecycle: without this, a
        # blocked port and an empty mempool are indistinguishable.
        self.zmqMonitor = self.zmqSubSocket.get_monitor_socket()
        self.connected = False
        self.zmqSubSocket.connect(self.url)

    def _drain_monitor(self):
        """Fold connection events into `self.connected`.

        Returns True if the connection state changed since the last call.
        """
        changed = False
        while True:
            try:
                event = zmq.utils.monitor.recv_monitor_message(
                    self.zmqMonitor, zmq.NOBLOCK
                )
            except zmq.Again:
                return changed
            except zmq.ZMQError:
                return changed

            was = self.connected
            if event['event'] == zmq.EVENT_CONNECTED:
                self.connected = True
            elif event['event'] in (
                zmq.EVENT_DISCONNECTED,
                zmq.EVENT_MONITOR_STOPPED,
                zmq.EVENT_CLOSED,
                zmq.EVENT_HANDSHAKE_FAILED_NO_DETAIL,
            ):
                self.connected = False
            if self.connected != was:
                changed = True
        return changed

    def start(self):
        node = BCHN()
        self.connect()
        poller = zmq.Poller()
        poller.register(self.zmqSubSocket, zmq.POLLIN)
        poller.register(self.zmqMonitor, zmq.POLLIN)
        last_state = None

        while True:
            try:
                events = dict(poller.poll(POLL_INTERVAL))
            except KeyboardInterrupt:
                self.zmqContext.destroy()
                return
            except zmq.ZMQError:
                events = {}
                LOGGER.exception(
                    'ZMQ poll failed, reconnecting in %ss.', RECONNECT_DELAY
                )
                time.sleep(RECONNECT_DELAY)
                try:
                    self.connect()
                    poller = zmq.Poller()
                    poller.register(self.zmqSubSocket, zmq.POLLIN)
                    poller.register(self.zmqMonitor, zmq.POLLIN)
                except Exception:
                    LOGGER.exception('ZMQ reconnect failed')
                continue

            if self.zmqMonitor in events:
                self._drain_monitor()

            # Report transitions only: a port blocked by a firewall retries
            # forever, and one line per attempt would be the log spam we are
            # fixing.
            if self.connected != last_state:
                last_state = self.connected
                if self.connected:
                    LOGGER.info('ZMQ subscribed to %s', self.url)
                else:
                    LOGGER.error(
                        'ZMQ cannot connect to %s (port blocked or node ZMQ '
                        'disabled); retrying in the background. Mempool '
                        'indexing continues from the block scanner.',
                        self.url
                    )

            if self.zmqSubSocket not in events:
                continue

            try:
                msg = self.zmqSubSocket.recv_multipart()
            except KeyboardInterrupt:
                self.zmqContext.destroy()
                return
            except zmq.ZMQError:
                # Socket died (node restart / tunnel drop). Reconnect instead
                # of crashing the listener and losing mempool coverage.
                LOGGER.exception(
                    'ZMQ socket error, reconnecting in %ss.', RECONNECT_DELAY
                )
                time.sleep(RECONNECT_DELAY)
                try:
                    self.connect()
                    poller = zmq.Poller()
                    poller.register(self.zmqSubSocket, zmq.POLLIN)
                    poller.register(self.zmqMonitor, zmq.POLLIN)
                    last_state = None
                except Exception:
                    LOGGER.exception('ZMQ reconnect failed')
                continue

            try:
                topic = msg[0].decode()
                body = msg[1]
                if topic != "rawtx":
                    continue

                tx_hex = body.hex()
                txid = transaction.calc_txid(tx_hex)
                LOGGER.info(f'Received mempool tx: {txid}')
                try:
                    tx = node.decode_raw_transaction(tx_hex)
                except BCHNUnavailable:
                    # Decoding needs the node. The block scanner indexes the
                    # transaction once it confirms, so dropping it here only
                    # costs mempool latency, not coverage.
                    LOGGER.warning(
                        'BCHN node unavailable, skipping mempool tx %s', txid
                    )
                    continue
                if not tx:
                    LOGGER.warning(f'Could not decode mempool tx: {txid}')
                    continue

                # Process inline (the decoded tx carries Decimal values that
                # Celery's JSON serializer cannot encode). Isolate failures so
                # one bad transaction does not kill the listener.
                try:
                    process_tx(tx)
                except Exception:
                    LOGGER.exception(f'Failed to process mempool tx: {txid}')
            except Exception:
                LOGGER.exception('Failed to handle mempool message')


class Command(BaseCommand):
    help = "Start mempool tracker using ZMQ"

    def handle(self, *args, **options):
        daemon = ZMQHandler()
        daemon.start()
