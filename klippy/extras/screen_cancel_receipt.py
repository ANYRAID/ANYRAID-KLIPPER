# Isolated SCREEN loopback cancellation journal. No webhook registration.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import base64
from contextlib import closing
from functools import wraps
import hashlib
import json
import sqlite3
import threading
import uuid

from .screen_start_receipt import (
    HEX32, IDENTIFIER, RECEIPT_DOMAIN, RECEIPT_FIELDS, SIGNATURE, UUID4,
    _base64url, _matches, _message)

CANCEL_FIELDS = RECEIPT_FIELDS + (
    'operationId', 'intentSha256', 'issuerEpoch', 'result')
CANCEL_DOMAIN = b'screen-history-cancel-receipt-v1\0'
TERMINAL_FIELDS = CANCEL_FIELDS + (
    'configDigest', 'planDigest', 'sourceEpoch', 'deviceEpoch',
    'heatIntentSha256', 'motion', 'heat', 'cleanupId', 'residual')
TERMINAL_DOMAIN = b'screen-history-cancel-terminal-v1\0'
BINDING = {'backendEpoch', 'taskId', 'configDigest', 'sourceEpoch',
           'startId', 'path', 'sha256', 'fixtureId'}
REQUEST_FIELDS = BINDING | {
    'kind', 'operationId', 'action', 'phase', 'printState'}
DEVICE_FIELDS = {'planDigest', 'deviceEpoch'}
TERMINAL_STATUS = {
    'motion': 'fenced_stopped', 'heat': 'extruder=0,heater_bed=0',
    'residual': 'none'}


def _exclusive(method):
    # A handler can yield to the reactor. Never queue another writer behind it.
    @wraps(method)
    def invoke(self, *args, **kwargs):
        if not self.lock.acquire(False):
            raise ValueError('Concurrent cancellation journal operation')
        try:
            return method(self, *args, **kwargs)
        finally:
            self.lock.release()
    return invoke


def _dispatch_message(start, request, command):
    values = ['screen-loopback-control-dispatch-v1', start['origin'],
              start['databaseGeneration'], command]
    values.extend(sorted(request.items()))
    return json.dumps(values, ensure_ascii=False,
                      separators=(',', ':')).encode('utf-8')


def _zero_targets(snapshot):
    targets = snapshot.get('targets')
    return (isinstance(targets, dict)
            and set(targets) == {'extruder', 'heater_bed'}
            and all(type(value) in (int, float) and value == 0
                    for value in targets.values()))


def _motion_stopped(snapshot):
    # Sample the motion sensor, queued work, work already handed to the
    # executor and delayed effects independently at the same boundary.
    return (snapshot.get('moving') is False
            and all(type(snapshot.get(field)) is int and snapshot[field] == 0
                    for field in ('pending', 'inFlight', 'residual')))


class _LoopbackBoundary:
    """One live simulated device. A restart can only read prior receipts."""
    def __init__(self, start, binding, device):
        self.start = start
        self.binding = binding
        self.device = device
        self.request = None
        self.command_attempts = set()
        self.fenced = self.stopped = self.cleared = False
        self.stage = 'dispatch'
        self.cleanup_id = None
        snapshot = self.sample(None, None)
        self.generation = snapshot.get('generation')
        if (type(self.generation) is not int or self.generation < 1
                or 'retiredGeneration' not in snapshot
                or snapshot['retiredGeneration'] is not None):
            raise ValueError('Invalid initial simulated queue')

    def sample(self, owner, cleanup_id):
        snapshot = self.device.snapshot()
        if (not isinstance(snapshot, dict)
                or snapshot.get('startId') != self.start['startId']
                or snapshot.get('deviceEpoch') != self.binding['deviceEpoch']
                or 'owner' not in snapshot or snapshot['owner'] != owner
                or snapshot.get('normalCancel') is not False
                or snapshot.get('onErrorGcode') is not False
                or 'cleanupId' not in snapshot
                or snapshot['cleanupId'] != cleanup_id
                or type(snapshot.get('cleanupCount')) is not int
                or snapshot['cleanupCount'] != int(cleanup_id is not None)):
            raise ValueError('Simulated cancellation owner changed')
        return snapshot

    def observe(self, fenced=False, cleanup_id=None):
        snapshot = self.sample(self.request['operationId'], cleanup_id)
        retired = self.generation if fenced else None
        if (type(snapshot.get('generation')) is not int
                or snapshot['generation'] != self.generation + int(fenced)
                or 'retiredGeneration' not in snapshot
                or type(snapshot['retiredGeneration']) is not type(retired)
                or snapshot['retiredGeneration'] != retired):
            raise ValueError('Simulated queue generation changed')
        return snapshot

    def idle(self, cleanup_id=None):
        snapshot = self.observe(True, cleanup_id)
        return _motion_stopped(snapshot) and _zero_targets(snapshot)

    def digest(self, command):
        payload = _dispatch_message(self.start, self.request, command)
        return hashlib.sha256(payload).hexdigest()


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
        self.lock = threading.Lock()
        self.boundary = None
        with closing(self._open()) as db, db:
            db.execute(
                'CREATE TABLE IF NOT EXISTS screen_cancellations ('
                'start_id TEXT NOT NULL PRIMARY KEY, '
                'operation_id TEXT NOT NULL UNIQUE, '
                'intent_digest TEXT NOT NULL, receipt TEXT)')
            db.execute(
                'CREATE TABLE IF NOT EXISTS screen_cancel_boundaries ('
                'start_id TEXT NOT NULL PRIMARY KEY, '
                'issuer_epoch TEXT NOT NULL, '
                'operation_id TEXT UNIQUE, heat_digest TEXT, '
                'cleanup_id TEXT UNIQUE, terminal TEXT)')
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

    def _start(self, request):
        start = self.pause.v_sd.print_stats.screen_start_receipt
        if (not start or set(start) != set(RECEIPT_FIELDS) | {'signature'}
                or start['origin'] != self.issuer.origin
                or start['authorityKeyId'] != self.issuer.authority
                or request['fixtureId'] != self.fixture_id
                or not _matches(IDENTIFIER, request['sourceEpoch'])
                or not _matches(HEX32, request['configDigest'])
                or request['path'] != start['filename']
                or request['sha256'] != start['fileSha256']
                or any(request[key] != start[key] for key in
                       ('startId', 'backendEpoch', 'taskId'))):
            raise ValueError('Invalid cancellation identity')
        self._verify(start, RECEIPT_DOMAIN, RECEIPT_FIELDS)
        return dict(start)

    @_exclusive
    def bind(self, request, device):
        # The fixture creates the device epoch at start. Never learn device
        # identity, plan or configuration from a later cancellation request.
        if (not isinstance(request, dict)
                or set(request) != BINDING | DEVICE_FIELDS | {'kind'}
                or request['kind'] != 'isolated_print_control_capability'
                or not _matches(HEX32, request['planDigest'])
                or not _matches(UUID4, request['deviceEpoch'])):
            raise ValueError('Invalid cancellation binding')
        start = self._start(request)
        sd = self.pause.v_sd
        state = sd.print_stats.state
        if (state not in ('printing', 'paused') or sd.current_file is None
                or sd.current_file.closed):
            raise ValueError('No active signed print')
        self._live(start, state)
        binding = {key: request[key] for key in BINDING | DEVICE_FIELDS}
        boundary = _LoopbackBoundary(start, binding, device)
        with closing(self._open()) as db, db:
            db.execute('PRAGMA synchronous = FULL')
            db.execute('INSERT INTO screen_cancel_boundaries '
                       '(start_id, issuer_epoch) VALUES (?, ?)',
                       (start['startId'], self.epoch))
            if db.execute('SELECT 1 FROM screen_cancellations '
                          'WHERE start_id=?', (start['startId'],)).fetchone():
                raise ValueError('Start already reserved')
            self._live(start, state)
        self.boundary = boundary

    def _accept(self, intent, command):
        if (not isinstance(intent, dict)
                or set(intent) != {'request', 'databaseGeneration',
                                   'command', 'signature'}
                or intent['command'] != command
                or not _matches(SIGNATURE, intent['signature'])):
            raise ValueError('Invalid cancellation envelope')
        request = intent['request']
        if (not isinstance(request, dict)
                or set(request) not in (REQUEST_FIELDS,
                                        REQUEST_FIELDS | DEVICE_FIELDS)
                or request['kind'] != 'isolated_print_control'
                or request['phase'] != 'before'
                or request['action'] != 'cancel'
                or request['printState'] not in ('printing', 'paused')
                or not _matches(IDENTIFIER, request['operationId'])):
            raise ValueError('Invalid cancellation request')
        request = dict(request)
        start = self._start(request)
        if intent['databaseGeneration'] != start['databaseGeneration']:
            raise ValueError('Invalid cancellation generation')
        payload = _dispatch_message(start, request, command)
        signature = base64.urlsafe_b64decode(intent['signature'] + '==')
        if _base64url(signature) != intent['signature']:
            raise ValueError('Invalid cancellation signature')
        self.issuer.verifier.verify(signature + payload)
        key = (start['startId'], request['operationId'],
               hashlib.sha256(payload).hexdigest())
        if set(request) == REQUEST_FIELDS and command == 'cancel':
            return start, request['printState'], key, None
        boundary = self.boundary
        if (not boundary or boundary.start != start
                or boundary.stage != 'dispatch'
                or command in boundary.command_attempts
                or any(request.get(k) != v
                       for k, v in boundary.binding.items())
                or boundary.request not in (None, request)):
            raise ValueError('Mismatched or repeated cancellation')
        state = request['printState']
        if boundary.fenced:
            state = 'cancelled'
        self._live(start, state)
        boundary.command_attempts.add(command)
        if boundary.request is None:
            # One reservation covers both orderings. Losing this live object
            # never permits resuming a half-executed pair after a restart.
            with closing(self._open()) as db, db:
                db.execute('PRAGMA synchronous = FULL')
                changed = db.execute(
                    'UPDATE screen_cancel_boundaries SET operation_id=? '
                    'WHERE start_id=? AND issuer_epoch=? '
                    'AND operation_id IS NULL AND NOT EXISTS '
                    '(SELECT 1 FROM screen_cancellations WHERE operation_id=?)',
                    (key[1], key[0], self.epoch, key[1]))
                if changed.rowcount != 1:
                    raise ValueError('Cancellation already claimed')
            boundary.request = request
            boundary.device.claim(key[1])
        boundary.observe(boundary.fenced)
        self._live(start, state)
        return start, state, key, boundary

    @_exclusive
    def dispatch(self, intent):
        start, state, key, boundary = self._accept(intent, 'cancel')
        self._live(start, state)
        # A crash on either side of the handler leaves a permanent reservation.
        with closing(self._open()) as db, db:
            db.execute('PRAGMA synchronous = FULL')
            db.execute('INSERT INTO screen_cancellations VALUES '
                       '(?, ?, ?, NULL)', key)
            if not boundary and db.execute(
                    'SELECT 1 FROM screen_cancel_boundaries '
                    'WHERE start_id=? OR operation_id=?', key[:2]).fetchone():
                raise ValueError('Bound device requires both signed commands')
            self._live(start, state)
        self._live(start, state)
        self.pause._handle_cancel_request(None)
        self._live(start, 'cancelled')
        receipt = dict(start, operationId=key[1], intentSha256=key[2],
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
        if boundary:
            boundary.observe()
            boundary.device.fence()
            boundary.stopped = _motion_stopped(boundary.observe(True))
            boundary.fenced = True

    @_exclusive
    def heat_clear(self, intent, callback):
        start, state, key, boundary = self._accept(intent, 'heat_clear')
        callback()
        self._live(start, state)
        if not _zero_targets(boundary.observe(boundary.fenced)):
            # Do not let a later zero reading repair a failed command.
            return
        with closing(self._open()) as db, db:
            db.execute('PRAGMA synchronous = FULL')
            changed = db.execute(
                'UPDATE screen_cancel_boundaries SET heat_digest=? '
                'WHERE start_id=? AND operation_id=? AND issuer_epoch=? '
                'AND heat_digest IS NULL', (key[2], key[0], key[1], self.epoch))
            if changed.rowcount != 1:
                raise ValueError('Heat reservation lost')
            self._live(start, state)
        boundary.cleared = True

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

    def _boundary(self, start_id, operation_id, stage):
        boundary = self.boundary
        if (not boundary or boundary.stage != stage or not boundary.request
                or boundary.start['startId'] != start_id
                or boundary.request['operationId'] != operation_id):
            raise ValueError('No matching live cancellation')
        return boundary

    def _safe(self, boundary, cleanup_id=None):
        self._live(boundary.start, 'cancelled')
        sd = self.pause.v_sd
        if (sd.is_active() or sd.current_file is not None or sd.cmd_from_sd
                or sd.pending_screen_start is not None
                or sd.preparing_screen_start
                or self.pause.pause_requested()
                or not boundary.stopped or not boundary.cleared
                or not boundary.idle(cleanup_id)):
            return False
        self._live(boundary.start, 'cancelled')
        return True

    def _handler(self, boundary):
        receipt = self.read(boundary.start['startId'],
                            boundary.request['operationId'])
        if (not receipt or receipt['issuerEpoch'] != self.epoch
                or receipt['intentSha256'] != boundary.digest('cancel')
                or any(receipt[k] != boundary.start[k]
                       for k in RECEIPT_FIELDS)):
            raise ValueError('Cancellation receipt changed')
        return receipt

    @_exclusive
    def stop(self, start_id, operation_id):
        boundary = self._boundary(start_id, operation_id, 'dispatch')
        boundary.stage = 'unconfirmed'
        if not self._safe(boundary):
            return False
        boundary.stage = 'stopped'
        return True

    @_exclusive
    def cleanup_before(self, start_id, operation_id, submission_id):
        boundary = self._boundary(start_id, operation_id, 'stopped')
        boundary.stage = 'unconfirmed'
        if not _matches(UUID4, submission_id) or not self._safe(boundary):
            raise ValueError('Unsafe cleanup submission')
        self._handler(boundary)
        # Reserve globally before the sole side effect. A failed callback or
        # lost reply leaves the reservation consumed, with no terminal proof.
        with closing(self._open()) as db, db:
            db.execute('PRAGMA synchronous = FULL')
            changed = db.execute(
                'UPDATE screen_cancel_boundaries SET cleanup_id=? '
                'WHERE start_id=? AND operation_id=? AND issuer_epoch=? '
                'AND heat_digest=? AND cleanup_id IS NULL',
                (submission_id, start_id, operation_id, self.epoch,
                 boundary.digest('heat_clear')))
            if changed.rowcount != 1:
                raise ValueError('Cleanup already reserved or unavailable')
        if not self._safe(boundary):
            raise ValueError('Simulated stop lost before cleanup')
        boundary.device.cleanup(submission_id)
        if not self._safe(boundary, submission_id):
            raise ValueError('Simulated cleanup unconfirmed')
        boundary.cleanup_id = submission_id
        boundary.stage = 'cleaning'
        return True

    @_exclusive
    def cleanup_after(self, start_id, operation_id, submission_id):
        boundary = self._boundary(start_id, operation_id, 'cleaning')
        boundary.stage = 'unconfirmed'
        if (submission_id != boundary.cleanup_id
                or not self._safe(boundary, submission_id)):
            raise ValueError('Simulated cleanup changed')
        receipt = self._handler(boundary)
        digest = boundary.digest('heat_clear')
        receipt.update(TERMINAL_STATUS)
        receipt.update(heatIntentSha256=digest, cleanupId=submission_id)
        for field in ('configDigest', 'planDigest',
                      'sourceEpoch', 'deviceEpoch'):
            receipt[field] = boundary.binding[field]
        with closing(self._open()) as db, db:
            db.execute('PRAGMA synchronous = FULL')
            db.execute('BEGIN IMMEDIATE')
            if not self._safe(boundary, submission_id):
                raise ValueError('Simulated stop lost before commit')
            message = _message(TERMINAL_DOMAIN, TERMINAL_FIELDS, receipt)
            signature = self.issuer.signer.signature(message)
            receipt['signature'] = _base64url(signature)
            changed = db.execute(
                'UPDATE screen_cancel_boundaries SET terminal=? '
                'WHERE start_id=? AND operation_id=? AND issuer_epoch=? '
                'AND heat_digest=? AND cleanup_id=? AND terminal IS NULL',
                (json.dumps(receipt), start_id, operation_id, self.epoch,
                 digest, submission_id))
            if changed.rowcount != 1 or not self._safe(boundary, submission_id):
                raise ValueError('Terminal reservation lost')
        boundary.stage = 'complete'
        return True

    def read_terminal(self, start_id, operation_id):
        with closing(self._open(readonly=True)) as db:
            row = db.execute(
                'SELECT terminal, issuer_epoch, heat_digest, cleanup_id '
                'FROM screen_cancel_boundaries '
                'WHERE start_id=? AND operation_id=?',
                (start_id, operation_id)).fetchone()
        self.issuer._check_database()
        if not row or row[0] is None:
            return None
        receipt = json.loads(row[0])
        handler = self.read(start_id, operation_id)
        if (not handler or not isinstance(receipt, dict)
                or set(receipt) != set(TERMINAL_FIELDS) | {'signature'}
                or any(receipt[k] != handler[k] for k in CANCEL_FIELDS)
                or (receipt['issuerEpoch'], receipt['heatIntentSha256'],
                    receipt['cleanupId']) != row[1:]
                or any(receipt[k] != v for k, v in TERMINAL_STATUS.items())
                or not _matches(UUID4, receipt['cleanupId'])
                or not _matches(UUID4, receipt['deviceEpoch'])
                or not _matches(IDENTIFIER, receipt['sourceEpoch'])
                or any(not _matches(HEX32, receipt[k]) for k in
                       ('heatIntentSha256', 'configDigest', 'planDigest'))):
            raise ValueError('Invalid saved terminal receipt')
        self._verify(receipt, TERMINAL_DOMAIN, TERMINAL_FIELDS)
        return receipt

    @_exclusive
    def safe_now(self, start_id, operation_id):
        # A valid historical receipt alone says nothing about the device now.
        boundary = self._boundary(start_id, operation_id, 'complete')
        receipt = self.read_terminal(start_id, operation_id)
        if (not receipt or receipt['issuerEpoch'] != self.epoch
                or receipt['cleanupId'] != boundary.cleanup_id
                or receipt['intentSha256'] != boundary.digest('cancel')
                or receipt['heatIntentSha256'] != boundary.digest('heat_clear')
                or not self._safe(boundary, boundary.cleanup_id)):
            raise ValueError('No current safe simulated device')
        return receipt
