# Isolated SCREEN loopback cancellation journal. No webhook registration.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import base64
from contextlib import closing
import hashlib
import json
import sqlite3
import uuid

from .screen_start_receipt import (
    HEX32, IDENTIFIER, RECEIPT_DOMAIN, RECEIPT_FIELDS, SIGNATURE, UUID4,
    _base64url, _matches, _message)

CANCEL_FIELDS = RECEIPT_FIELDS + (
    'operationId', 'intentSha256', 'issuerEpoch', 'result')
CANCEL_DOMAIN = b'screen-history-cancel-receipt-v1\0'
REQUEST_FIELDS = {
    'kind', 'backendEpoch', 'taskId', 'configDigest', 'sourceEpoch',
    'startId', 'path', 'sha256', 'fixtureId', 'operationId', 'action',
    'phase', 'printState'}


class LoopbackCancelJournal:
    def __init__(self, pause_resume, fixture_id):
        from libnacl.sign import Verifier
        if not _matches(HEX32, fixture_id):
            raise ValueError('Invalid loopback identity')
        self.fixture_id = fixture_id
        self.pause = pause_resume
        self.issuer = pause_resume.v_sd.screen_start_receipt
        self.verifier = Verifier(self.issuer.signer.hex_vk())
        self.epoch = str(uuid.uuid4())
        with closing(self._open()) as db, db:
            db.execute(
                'CREATE TABLE IF NOT EXISTS screen_cancellations ('
                'start_id TEXT NOT NULL PRIMARY KEY, '
                'operation_id TEXT NOT NULL UNIQUE, '
                'intent_digest TEXT NOT NULL, receipt TEXT)')
        self.issuer._check_database()

    def _open(self, readonly=False):
        if self.issuer.database_fd is None:
            raise ValueError('Closed cancellation journal')
        self.issuer._check_database()
        mode = 'ro' if readonly else 'rw'
        uri = self.issuer.database.as_uri() + '?mode=' + mode
        return sqlite3.connect(uri, uri=True, timeout=0)

    def _live(self, start, state):
        sd = self.pause.v_sd
        stats = sd.print_stats
        if (sd.screen_start_receipt is not self.issuer
                or self.issuer.database_fd is None
                or stats.screen_start_receipt != start
                or stats.filename != start['filename'] or stats.state != state):
            raise ValueError('Cancellation start changed')
        self.issuer._check_database()

    def _verify(self, receipt, domain, fields):
        encoded = receipt['signature']
        if not _matches(SIGNATURE, encoded):
            raise ValueError('Invalid receipt signature')
        signature = base64.urlsafe_b64decode(encoded + '==')
        if _base64url(signature) != encoded:
            raise ValueError('Invalid receipt signature')
        self.verifier.verify(signature + _message(domain, fields, receipt))

    def dispatch(self, intent):
        if (not isinstance(intent, dict)
                or set(intent) != {'request', 'databaseGeneration',
                                   'command', 'signature'}
                or intent['command'] != 'cancel'
                or not _matches(SIGNATURE, intent['signature'])):
            raise ValueError('Invalid cancellation envelope')
        request = intent['request']
        start = self.pause.v_sd.print_stats.screen_start_receipt
        if (not start or set(start) != set(RECEIPT_FIELDS) | {'signature'}
                or start['origin'] != self.issuer.origin
                or start['authorityKeyId'] != self.issuer.authority
                or intent['databaseGeneration'] != start['databaseGeneration']
                or not isinstance(request, dict)
                or set(request) != REQUEST_FIELDS
                or request['kind'] != 'isolated_print_control'
                or request['phase'] != 'before'
                or request['action'] != 'cancel'
                or request['printState'] not in ('printing', 'paused')
                or request['fixtureId'] != self.fixture_id
                or not _matches(IDENTIFIER, request['operationId'])
                or not _matches(IDENTIFIER, request['sourceEpoch'])
                or not _matches(HEX32, request['configDigest'])
                or request['path'] != start['filename']
                or request['sha256'] != start['fileSha256']
                or any(request[key] != start[key] for key in
                       ('startId', 'backendEpoch', 'taskId'))):
            raise ValueError('Invalid cancellation identity')
        self._verify(start, RECEIPT_DOMAIN, RECEIPT_FIELDS)
        values = ['screen-loopback-control-dispatch-v1', start['origin'],
                  start['databaseGeneration'], 'cancel']
        values.extend(sorted(request.items()))
        payload = json.dumps(values, ensure_ascii=False,
                             separators=(',', ':')).encode('utf-8')
        signature = base64.urlsafe_b64decode(intent['signature'] + '==')
        if _base64url(signature) != intent['signature']:
            raise ValueError('Invalid cancellation signature')
        self.issuer.verifier.verify(signature + payload)
        start = dict(start)
        state = request['printState']
        digest = hashlib.sha256(payload).hexdigest()
        key = start['startId'], request['operationId'], digest
        self._live(start, state)
        # A crash on either side of the handler leaves a permanent reservation.
        with closing(self._open()) as db, db:
            db.execute('PRAGMA synchronous = FULL')
            db.execute('INSERT INTO screen_cancellations VALUES '
                       '(?, ?, ?, NULL)', key)
            self._live(start, state)
        self._live(start, state)
        self.pause._handle_cancel_request(None)
        self._live(start, 'cancelled')
        receipt = dict(start, operationId=key[1], intentSha256=digest,
                       issuerEpoch=self.epoch, result='handler_returned')
        message = _message(CANCEL_DOMAIN, CANCEL_FIELDS, receipt)
        receipt['signature'] = _base64url(self.issuer.signer.signature(message))
        with closing(self._open()) as db, db:
            db.execute('PRAGMA synchronous = FULL')
            changed = db.execute(
                'UPDATE screen_cancellations SET receipt=? WHERE '
                'start_id=? AND operation_id=? AND intent_digest=? '
                'AND receipt IS NULL', (json.dumps(receipt),) + key)
            if changed.rowcount != 1:
                raise ValueError('Cancellation reservation lost')
            self._live(start, 'cancelled')
        self._live(start, 'cancelled')

    def read(self, start_id, operation_id):
        with closing(self._open(readonly=True)) as db:
            row = db.execute(
                'SELECT receipt, intent_digest FROM screen_cancellations '
                'WHERE start_id=? AND operation_id=?',
                (start_id, operation_id)).fetchone()
        self.issuer._check_database()
        if not row or row[0] is None:
            return None
        receipt = json.loads(row[0])
        if (not isinstance(receipt, dict)
                or set(receipt) != set(CANCEL_FIELDS) | {'signature'}
                or receipt['startId'] != start_id
                or receipt['operationId'] != operation_id
                or receipt['origin'] != self.issuer.origin
                or receipt['authorityKeyId'] != self.issuer.authority
                or receipt['intentSha256'] != row[1]
                or receipt['result'] != 'handler_returned'
                or not _matches(UUID4, receipt['issuerEpoch'])):
            raise ValueError('Invalid saved cancellation')
        self._verify(receipt, CANCEL_DOMAIN, CANCEL_FIELDS)
        return receipt
