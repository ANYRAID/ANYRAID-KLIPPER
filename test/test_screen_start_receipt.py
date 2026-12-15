# Offline tests of the authenticated virtual SD start boundary.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'klippy'))

from gcode import CommandError, GCodeDispatch
from extras import pause_resume, print_stats, screen_start_receipt
from extras import screen_cancel_receipt, virtual_sdcard
from webhooks import GCodeHelper, QueryStatusHelper, WebRequest, WebRequestError


class OfflineReactor:
    NOW = 0.
    NEVER = float('inf')

    def __init__(self):
        self.paused = lambda: None
        self.timers = []

    def monotonic(self):
        return time.monotonic()

    def register_timer(self, callback, when):
        self.timers.append(callback)
        return callback

    def unregister_timer(self, timer):
        self.timers.remove(timer)

    def pause(self, when):
        self.paused()

    def mutex(self):
        return OfflineMutex()

    def assert_no_pause(self):
        return nullcontext()

    def completion(self):
        return OfflineCompletion(self)


class OfflineCompletion:
    def __init__(self, reactor):
        self.reactor = reactor

    def complete(self, value):
        self.value = value

    def wait(self):
        self.reactor.timers[0](self.reactor.monotonic())
        return self.value


class OfflineMutex:
    def __enter__(self):
        pass

    def __exit__(self, *exc):
        pass

    def test(self):
        return False


class OfflineExecutor:
    def submit(self, callback, *args, **kwargs):
        return callback(*args, **kwargs)

    def wrap_obj(self, obj):
        return obj


class OfflinePrinter:
    command_error = CommandError
    config_error = ValueError

    def __init__(self):
        self.reactor = OfflineReactor()
        self.events = {}
        self.objects = {
            'gcode': GCodeDispatch(self),
            'webhooks': SimpleNamespace(register_endpoint=lambda *args: None),
            'gcode_move': SimpleNamespace(get_status=lambda _: {
                'position': SimpleNamespace(e=0.), 'extrude_factor': 1.}),
            'aio_executor': SimpleNamespace(
                allocate_executor=lambda _: OfflineExecutor()),
            'gcode_macro': SimpleNamespace(load_template=lambda *args: None)
        }

    def get_start_args(self):
        return {}

    def get_reactor(self):
        return self.reactor

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def load_object(self, config, name):
        if name == 'print_stats':
            self.objects[name] = print_stats.PrintStats(config)
        return self.objects[name]

    def register_event_handler(self, name, callback):
        self.events.setdefault(name, []).append(callback)

    def send_event(self, name):
        for callback in self.events.get(name, ()):
            callback()


class OfflineSubscriber:
    def __init__(self):
        self.notifications = []

    def is_closed(self):
        return False

    def send(self, message):
        self.notifications.append(message['params']['status'])


class OfflineConfig:
    error = ValueError

    def __init__(self, printer, values):
        self.printer = printer
        self.values = values

    def get_printer(self):
        return self.printer

    def get(self, name):
        return self.values[name]

    def getboolean(self, name, default):
        return self.values.get(name, default)


class OfflineKlippy:
    def __init__(self, gcode_dir, state_dir, seed_path, origin,
                 authority_key_id, dispatch_public_key, enabled=True):
        self.printer = OfflinePrinter()
        self.gcode = self.printer.objects['gcode']
        self.dispatched = []
        self.gcode.run_script = self.dispatched.append
        self.reactor = self.printer.reactor
        self.sd = virtual_sdcard.VirtualSD(OfflineConfig(self.printer, {
            'path': str(gcode_dir), 'screen_start_receipts': enabled,
            'screen_start_origin': origin,
            'screen_start_authority_key_id': authority_key_id,
            'screen_start_dispatch_public_key': dispatch_public_key,
            'screen_start_signing_key': str(seed_path),
            'screen_start_state_dir': str(state_dir)
        }))
        self.printer.objects['virtual_sdcard'] = self.sd
        self.gcode._handle_ready()
        self.webhook = GCodeHelper(self.printer)
        self.query = QueryStatusHelper(self.printer)
        self.subscriber = OfflineSubscriber()
        request = WebRequest(self.subscriber, json.dumps({
            'method': 'objects/subscribe', 'params': {
                'objects': {'print_stats': None}}}).encode())
        self.query._handle_subscribe(request)
        self.print_updates = self.subscriber.notifications

    def request_script(self, **params):
        request = WebRequest(None, json.dumps({
            'method': 'gcode/script', 'params': params}).encode())
        self.webhook._handle_script(request)

    def submit(self, intent):
        self.request_script(anyraid_start_intent=intent)

    def status(self):
        return self.sd.print_stats.get_status(self.reactor.monotonic())

    def close(self):
        self.printer.send_event('klippy:disconnect')

    def run_start(self):
        observed = []
        self.reactor.paused = lambda: observed.append(self.status())
        self.sd.work_timer(self.reactor.monotonic())
        return next((status for status in observed
                     if status['state'] == 'printing'), None)


def make_klippy(gcode_dir, state_dir, seed_path, origin, authority_key_id,
                dispatch_public_key, enabled=True):
    return OfflineKlippy(gcode_dir, state_dir, seed_path, origin,
                         authority_key_id, dispatch_public_key, enabled)


class OfflineCancelDevice:
    def __init__(self, start_id, epoch):
        self.state = {
            'startId': start_id, 'deviceEpoch': epoch, 'owner': None,
            'generation': 7, 'retiredGeneration': None,
            'moving': True, 'pending': 3, 'inFlight': 1, 'residual': 0,
            'targets': {'extruder': 255, 'heater_bed': 85},
            'normalCancel': False, 'onErrorGcode': False,
            'cleanupCount': 0, 'cleanupId': None}

    def snapshot(self):
        return dict(self.state)

    def claim(self, owner):
        self.state['owner'] = owner

    def fence(self):
        self.state.update(generation=8, retiredGeneration=7, moving=False,
                          pending=0, inFlight=0)

    def clear(self):
        self.state['targets'] = {'extruder': 0, 'heater_bed': 0}

    def cleanup(self, submission):
        self.state['cleanupCount'] += 1
        self.state['cleanupId'] = submission


class ScreenStartReceiptTest(unittest.TestCase):
    def setUp(self):
        from libnacl.sign import Signer

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.gcode_dir = root / 'gcodes'
        self.gcode_dir.mkdir()
        self.state_dir = root / 'private'
        self.state_dir.mkdir(mode=0o700)
        self.filename = '子目录/sample.gcode'
        self.path = self.gcode_dir / self.filename
        self.path.parent.mkdir()
        self.contents = b'; original file\n'
        self.path.write_bytes(self.contents)
        self.seed_path = self.state_dir / 'issuer'
        self.seed_path.write_text('6b' * 32 + '\n')
        self.seed_path.chmod(0o600)
        self.issuer = Signer(bytes.fromhex('6b' * 32))
        self.dispatch = Signer(bytes.fromhex('44' * 32))
        self.origin = 'http://127.0.0.1:7125'
        self.authority_key_id = '3d' * 32
        self.klippy = self.new_klippy()

    def new_klippy(self, enabled=True):
        result = make_klippy(
            self.gcode_dir, self.state_dir, self.seed_path, self.origin,
            self.authority_key_id, self.dispatch.vk.hex(), enabled)
        self.addCleanup(result.close)
        return result

    def intent(self, **kwargs):
        values = {
            'origin': self.origin, 'databaseGeneration': str(uuid.uuid4()),
            'backendEpoch': 'epoch-1', 'taskId': 'task-1',
            'startId': str(uuid.uuid4()),
            'authorityKeyId': self.authority_key_id, 'filename': self.filename,
            'fileSha256': hashlib.sha256(self.contents).hexdigest(),
            'expiresAt': int(time.time()) + 30, **kwargs
        }
        msg = screen_start_receipt._message(
            screen_start_receipt.INTENT_DOMAIN,
            screen_start_receipt.INTENT_FIELDS, values)
        values['signature'] = screen_start_receipt._base64url(
            self.dispatch.signature(msg))
        return values

    def install_pause_resume(self, klippy):
        config = SimpleNamespace(get_printer=lambda: klippy.printer,
                                 getfloat=lambda name, default: default)
        pause = pause_resume.PauseResume(config)
        klippy.printer.objects['pause_resume'] = pause
        pause.handle_connect()
        # Keep position save/restore commands out of the offline worker.
        klippy.gcode.run_script_from_command = lambda _: None
        return pause

    def pause_job(self, klippy, signed=True, command='PAUSE', install=True):
        if install:
            self.install_pause_resume(klippy)
        self.contents = b'; first\n' + command.encode() + b'\n; last\n'
        self.path.write_bytes(self.contents)
        if signed:
            klippy.submit(self.intent(taskId=str(uuid.uuid4())))
        else:
            GCodeDispatch.run_script(klippy.gcode,
                                     'SDCARD_PRINT_FILE FILENAME='
                                     + self.filename)

        def dispatch(line):
            if line == command:
                GCodeDispatch.run_script(klippy.gcode, line)
            else:
                klippy.dispatched.append(line)

        with patch.object(klippy.gcode, 'run_script', dispatch):
            klippy.run_start()
        self.assertEqual(klippy.status()['state'], 'paused')
        self.assertEqual(klippy.dispatched, ['; first'])
        self.assertIsNone(klippy.sd.work_timer)
        self.assertIsNotNone(klippy.sd.current_file)

    def signed_cancel(self, command='cancel', **changes):
        start = self.klippy.status()['anyraid_start_receipt']
        request = {
            'kind': 'isolated_print_control', 'phase': 'before',
            'action': 'cancel', 'operationId': 'op-1', 'printState': 'paused',
            'backendEpoch': start['backendEpoch'], 'taskId': start['taskId'],
            'startId': start['startId'], 'path': start['filename'],
            'sha256': start['fileSha256'], 'fixtureId': '1' * 64,
            'sourceEpoch': 'source', 'configDigest': 'a' * 64, **changes}
        generation = start['databaseGeneration']
        values = ['screen-loopback-control-dispatch-v1', self.origin,
                  generation, command, *sorted(request.items())]
        payload = json.dumps(values, ensure_ascii=False,
                             separators=(',', ':')).encode()
        signature = screen_start_receipt._base64url(
            self.dispatch.signature(payload))
        return {'request': request, 'databaseGeneration': generation,
                'command': command, 'signature': signature}

    def cancel_journal(self, k):
        return screen_cancel_receipt.LoopbackCancelJournal(
            k.printer.lookup_object('pause_resume'), '1' * 64)

    def bound_cancel(self):
        self.klippy = k = self.new_klippy()
        self.pause_job(k)
        k.gcode.run_script = lambda cmd: GCodeDispatch.run_script(k.gcode, cmd)
        journal = self.cancel_journal(k)
        params = dict(operationId=str(uuid.uuid4()), planDigest='d' * 64,
                      deviceEpoch=str(uuid.uuid4()))
        cancel = self.signed_cancel(**params)
        heat = self.signed_cancel('heat_clear', **params)
        request = cancel['request']
        capability = dict(request, kind='isolated_print_control_capability')
        for key in ('phase', 'action', 'operationId', 'printState'):
            del capability[key]
        device = OfflineCancelDevice(request['startId'], params['deviceEpoch'])
        journal.bind(capability, device)
        return (journal, device, cancel, heat,
                (request['startId'], params['operationId']))

    def test_cancel_terminal_both_orders_and_history_only_restart(self):
        for heat_first in (True, False):
            journal, device, cancel, heat, ids = self.bound_cancel()
            if heat_first:
                journal.heat_clear(heat, device.clear)
                self.assertIsNone(journal.read(*ids))
                journal.dispatch(cancel)
            else:
                journal.dispatch(cancel)
                self.assertEqual(journal.read(*ids)['result'],
                                 'handler_returned')
                journal.heat_clear(heat, device.clear)
            self.assertTrue(journal.stop(*ids))
            submission = str(uuid.uuid4())
            self.assertTrue(journal.cleanup_before(*ids, submission))
            self.assertIsNone(journal.read_terminal(*ids))
            self.assertTrue(journal.cleanup_after(*ids, submission))
            receipt = journal.read_terminal(*ids)
            self.assertEqual(journal.safe_now(*ids), receipt)
            self.assertEqual(receipt['cleanupId'], submission)
            self.assertEqual(receipt['motion'], 'fenced_stopped')
            self.assertEqual(receipt['heat'], 'extruder=0,heater_bed=0')
            self.assertEqual(receipt['residual'], 'none')
            for key in ('deviceEpoch', 'configDigest', 'planDigest',
                        'sourceEpoch'):
                self.assertEqual(receipt[key], cancel['request'][key])
            handler = journal.read(*ids)
            for key in screen_cancel_receipt.CANCEL_FIELDS:
                self.assertEqual(receipt[key], handler[key])
            values = ['screen-loopback-control-dispatch-v1', self.origin,
                      heat['databaseGeneration'], 'heat_clear',
                      *sorted(heat['request'].items())]
            message = json.dumps(values, ensure_ascii=False,
                                 separators=(',', ':')).encode()
            self.assertEqual(receipt['heatIntentSha256'],
                             hashlib.sha256(message).hexdigest())
            self.assertNotEqual(receipt['signature'], handler['signature'])
            self.klippy.close()
            k = self.new_klippy()
            self.install_pause_resume(k)
            reader = self.cancel_journal(k)
            self.assertEqual(reader.read_terminal(*ids), receipt)
            self.assertIsNone(reader.read_terminal(ids[0], 'other'))
            with self.assertRaises(ValueError):
                reader.safe_now(*ids)
            with self.assertRaises(ValueError):
                reader.cleanup_after(*ids, submission)
            self.assertEqual(device.state['cleanupCount'], 1)
            receipt['planDigest'] = 'e' * 64
            with sqlite3.connect(reader.issuer.database) as db:
                db.execute('UPDATE screen_cancel_boundaries SET terminal=? '
                           'WHERE start_id=?', (json.dumps(receipt), ids[0]))
            db.close()
            with self.assertRaises(ValueError):
                reader.read_terminal(*ids)

    def test_cancel_bound_commands_reject_substitution_and_replay(self):
        journal, device, cancel, heat, ids = self.bound_cancel()
        for field, value in (('planDigest', '0' * 64),
                             ('deviceEpoch', str(uuid.uuid4())),
                             ('sourceEpoch', 'another'),
                             ('configDigest', 'b' * 64),
                             ('path', 'other.gcode')):
            request = dict(cancel['request'])
            request[field] = value
            with self.assertRaises(ValueError):
                journal.dispatch(self.signed_cancel(**request))
        with self.assertRaises(ValueError):
            journal.dispatch(self.signed_cancel())
        with self.assertRaises(ValueError):
            journal.heat_clear(dict(cancel, command='heat_clear'), device.clear)
        self.assertIsNone(device.state['owner'])
        self.assertEqual(device.state['targets']['extruder'], 255)
        journal.heat_clear(heat, device.clear)
        for other in (journal, self.cancel_journal(self.klippy)):
            with self.assertRaises(ValueError):
                other.heat_clear(heat, self.fail)
        for change in (dict(operationId='other'), dict(printState='printing')):
            with self.assertRaises(ValueError):
                journal.dispatch(self.signed_cancel(
                    **dict(cancel['request'], **change)))
        journal.dispatch(cancel)
        with self.assertRaises(ValueError):
            journal.dispatch(cancel)
        self.assertTrue(journal.stop(*ids))
        with self.assertRaises(ValueError):
            journal.stop(*ids)
        self.assertIsNone(journal.read_terminal(*ids))

    def test_cancel_stop_requires_both_targets_at_clear_and_stop(self):
        for targets in ({'heater_bed': 0}, {'extruder': 0},
                        {'extruder': 255, 'heater_bed': 0},
                        {'extruder': 0, 'heater_bed': 85},
                        {'extruder': False, 'heater_bed': 0},
                        {'extruder': 0, 'heater_bed': 0, 'other': 0}):
            with self.subTest(targets=targets):
                journal, device, cancel, heat, ids = self.bound_cancel()
                journal.heat_clear(
                    heat, lambda: device.state.update(targets=targets))
                journal.dispatch(cancel)
                device.clear()
                self.assertFalse(journal.stop(*ids))
                self.assertEqual(journal.read(*ids)['result'],
                                 'handler_returned')
                self.assertIsNone(journal.read_terminal(*ids))
                with self.assertRaises(ValueError):
                    journal.cleanup_before(*ids, str(uuid.uuid4()))
                self.assertEqual(device.state['cleanupCount'], 0)

    def test_cancel_stop_rejects_motion_and_stale_queue_evidence(self):
        for fault in (dict(moving=True), dict(pending=1), dict(inFlight=1),
                      dict(residual=1), dict(inFlight=False),
                      dict(targets={'heater_bed': 0})):
            with self.subTest(fault=fault):
                journal, device, cancel, heat, ids = self.bound_cancel()
                journal.dispatch(cancel)
                journal.heat_clear(heat, device.clear)
                device.state.update(fault)
                self.assertFalse(journal.stop(*ids))
                with self.assertRaises(ValueError):
                    journal.stop(*ids)
                self.assertIsNone(journal.read_terminal(*ids))

    def test_cancel_old_queue_cannot_drain_away_a_failed_handoff(self):
        journal, device, cancel, heat, ids = self.bound_cancel()
        fence = device.fence

        def handoff():
            fence()
            device.state['inFlight'] = 1

        device.fence = handoff
        journal.dispatch(cancel)
        device.state['inFlight'] = 0
        journal.heat_clear(heat, device.clear)
        self.assertFalse(journal.stop(*ids))
        self.assertIsNone(journal.read_terminal(*ids))

    def test_cancel_changed_evidence_blocks_cleanup_before_submission(self):
        for fault in ('generation', 'handler', 'heat'):
            with self.subTest(fault=fault):
                journal, device, cancel, heat, ids = self.bound_cancel()
                journal.dispatch(cancel)
                journal.heat_clear(heat, device.clear)
                self.assertTrue(journal.stop(*ids))
                with sqlite3.connect(journal.issuer.database) as db:
                    if fault == 'generation':
                        device.state['generation'] -= 1
                    elif fault == 'handler':
                        db.execute('UPDATE screen_cancellations SET '
                                   'receipt=NULL WHERE start_id=?', ids[:1])
                    else:
                        db.execute('UPDATE screen_cancel_boundaries SET '
                                   'heat_digest=? WHERE start_id=?',
                                   ('0' * 64, ids[0]))
                db.close()
                with self.assertRaises(ValueError):
                    journal.cleanup_before(*ids, str(uuid.uuid4()))
                self.assertEqual(device.state['cleanupCount'], 0)
                self.assertIsNone(journal.read_terminal(*ids))

    def test_cancel_interrupted_heat_or_cleanup_cannot_retry(self):
        journal, device, cancel, heat, ids = self.bound_cancel()

        def interrupted_heat():
            device.clear()
            raise OSError('lost callback')

        with self.assertRaises(OSError):
            journal.heat_clear(heat, interrupted_heat)
        with self.assertRaises(ValueError):
            journal.heat_clear(heat, self.fail)
        journal.dispatch(cancel)
        self.assertFalse(journal.stop(*ids))

        journal, device, cancel, heat, ids = self.bound_cancel()
        journal.dispatch(cancel)
        journal.heat_clear(heat, device.clear)
        self.assertTrue(journal.stop(*ids))
        cleanup = device.cleanup
        submission = str(uuid.uuid4())

        def interrupted_cleanup(value):
            with sqlite3.connect(journal.issuer.database) as db:
                row = db.execute(
                    'SELECT cleanup_id, terminal FROM screen_cancel_boundaries '
                    'WHERE start_id=?', (ids[0],)).fetchone()
            db.close()
            self.assertEqual(row, (value, None))
            with ThreadPoolExecutor(1) as pool:
                race = pool.submit(journal.cleanup_before, *ids, value)
                with self.assertRaises(ValueError):
                    race.result(timeout=2)
            cleanup(value)
            raise OSError('interrupted after submission')

        device.cleanup = interrupted_cleanup
        with self.assertRaises(OSError):
            journal.cleanup_before(*ids, submission)
        for other in (journal, self.cancel_journal(self.klippy)):
            with self.assertRaises(ValueError):
                other.cleanup_before(*ids, str(uuid.uuid4()))
            with self.assertRaises(ValueError):
                other.cleanup_after(*ids, submission)
            self.assertIsNone(other.read_terminal(*ids))
        self.assertEqual(device.state['cleanupCount'], 1)

    def test_cancel_rollback_after_cleanup_blocks_signature(self):
        for fault in (dict(deviceEpoch=str(uuid.uuid4())), dict(generation=7),
                      dict(retiredGeneration=6), dict(owner='other'),
                      dict(normalCancel=True), dict(onErrorGcode=True),
                      dict(targets={'extruder': 0}), dict(residual=1),
                      dict(cleanupCount=2)):
            with self.subTest(fault=fault):
                journal, device, cancel, heat, ids = self.bound_cancel()
                journal.dispatch(cancel)
                journal.heat_clear(heat, device.clear)
                self.assertTrue(journal.stop(*ids))
                submission = str(uuid.uuid4())
                self.assertTrue(journal.cleanup_before(*ids, submission))
                previous = device.snapshot()
                device.state.update(fault)
                with self.assertRaises(ValueError):
                    journal.cleanup_after(*ids, submission)
                device.state = previous
                with self.assertRaises(ValueError):
                    journal.cleanup_after(*ids, submission)
                self.assertIsNone(journal.read_terminal(*ids))

    def test_cancel_unique_cleanup_and_current_safety(self):
        submission = str(uuid.uuid4())
        journal, device, cancel, heat, ids = self.bound_cancel()
        journal.dispatch(cancel)
        journal.heat_clear(heat, device.clear)
        self.assertTrue(journal.stop(*ids))
        journal.cleanup_before(*ids, submission)
        journal.cleanup_after(*ids, submission)
        terminal = journal.read_terminal(*ids)
        for fault in (dict(moving=True), dict(pending=1), dict(generation=7),
                      dict(deviceEpoch=str(uuid.uuid4())), dict(residual=1),
                      dict(targets={'extruder': 255, 'heater_bed': 0})):
            with patch.dict(device.state, fault):
                with self.assertRaises(ValueError):
                    journal.safe_now(*ids)
                self.assertEqual(journal.read_terminal(*ids), terminal)
        journal, device, cancel, heat, ids = self.bound_cancel()
        journal.dispatch(cancel)
        journal.heat_clear(heat, device.clear)
        self.assertTrue(journal.stop(*ids))
        with self.assertRaises(sqlite3.IntegrityError):
            journal.cleanup_before(*ids, submission)
        self.assertEqual(device.state['cleanupCount'], 0)
        self.assertIsNone(journal.read_terminal(*ids))

    def test_cancel_receipt_uses_original_start_and_survives_restart(self):
        k = self.klippy
        self.pause_job(k)
        journal = self.cancel_journal(k)
        intent = self.signed_cancel()
        start_id = intent['request']['startId']
        with patch.object(k.gcode, 'run_script',
                          lambda cmd: GCodeDispatch.run_script(k.gcode, cmd)):
            journal.dispatch(intent)
        self.assertEqual(k.status()['state'], 'cancelled')
        receipt = journal.read(start_id, 'op-1')
        self.assertEqual(receipt['result'], 'handler_returned')
        self.assertEqual(receipt['issuerEpoch'], journal.epoch)
        self.assertIsNone(journal.read(start_id, 'other'))
        self.assertIsNone(journal.read(str(uuid.uuid4()), 'op-1'))
        k.close()
        restarted = self.new_klippy()
        self.install_pause_resume(restarted)
        reader = self.cancel_journal(restarted)
        self.assertNotEqual(reader.epoch, journal.epoch)
        self.assertEqual(reader.read(start_id, 'op-1'), receipt)
        with self.assertRaises(ValueError):
            reader.dispatch(intent)
        self.assertFalse(restarted.dispatched)
        with sqlite3.connect(reader.issuer.database) as db:
            receipt['issuerEpoch'] = reader.epoch
            db.execute('UPDATE screen_cancellations SET receipt=?',
                       (json.dumps(receipt),))
        db.close()
        with self.assertRaises(ValueError):
            reader.read(start_id, 'op-1')

    def test_cancel_mismatch_and_interruption_never_redispatch(self):
        k = self.klippy
        self.pause_job(k)
        journal = self.cancel_journal(k)
        intent = self.signed_cancel()
        start_id = intent['request']['startId']
        altered = self.signed_cancel()
        altered['request']['operationId'] = 'another'
        for wrong in (altered, self.signed_cancel(startId=str(uuid.uuid4())),
                      self.signed_cancel(backendEpoch='other'),
                      self.signed_cancel(taskId='other'),
                      self.signed_cancel(sha256='f' * 64),
                      self.signed_cancel(fixtureId='b' * 64),
                      dict(intent, databaseGeneration=str(uuid.uuid4()))):
            with self.assertRaises(ValueError):
                journal.dispatch(wrong)
        with patch.object(k.gcode, 'run_script', side_effect=OSError) as call:
            with self.assertRaises(OSError):
                journal.dispatch(intent)
            reopened = self.cancel_journal(k)
            for replay in (intent, self.signed_cancel(operationId='op-2')):
                with self.assertRaises(sqlite3.IntegrityError):
                    reopened.dispatch(replay)
            call.assert_called_once_with('CANCEL_PRINT')
        self.assertIsNone(reopened.read(start_id, 'op-1'))
        GCodeDispatch.run_script(k.gcode, 'CANCEL_PRINT')
        self.assertIsNone(reopened.read(start_id, 'op-1'))

    def test_cancel_interrupted_after_handler_has_no_receipt(self):
        k = self.klippy
        self.pause_job(k)
        journal = self.cancel_journal(k)
        intent = self.signed_cancel()

        def interrupted(cmd):
            GCodeDispatch.run_script(k.gcode, cmd)
            raise OSError('interrupted before commit')

        with patch.object(k.gcode, 'run_script', interrupted):
            with self.assertRaises(OSError):
                journal.dispatch(intent)
        self.assertEqual(k.status()['state'], 'cancelled')
        self.assertIsNone(self.cancel_journal(k).read(
            intent['request']['startId'], 'op-1'))

    def test_paused_signed_job_rejects_replacement_until_complete(self):
        k = self.klippy
        self.pause_job(k)
        previous = k.sd.current_file
        position = k.sd.file_position
        receipt = k.status()['anyraid_start_receipt']
        (self.gcode_dir / 'next.gcode').write_bytes(b'; next\n')
        next_intent = self.intent(taskId='task-2')
        with self.assertRaises(CommandError):
            k.submit(next_intent)
        for command in ('M23 next.gcode',
                        'SDCARD_PRINT_FILE FILENAME=next.gcode'):
            with self.assertRaises(CommandError):
                GCodeDispatch.run_script(k.gcode, command)
        self.assertIs(k.sd.current_file, previous)
        self.assertFalse(previous.closed)
        self.assertEqual(k.sd.file_position, position)
        self.assertEqual(k.status()['anyraid_start_receipt'], receipt)
        GCodeDispatch.run_script(k.gcode, 'RESUME')
        k.run_start()
        self.assertEqual(k.dispatched, ['; first', '; last'])
        self.assertEqual(k.status()['state'], 'complete')
        self.assertEqual(k.status()['anyraid_start_receipt'], receipt)
        self.assertEqual(k.print_updates[-1]['print_stats']['state'],
                         'complete')
        with self.assertRaises(CommandError):
            GCodeDispatch.run_script(k.gcode, 'M24')
        k.submit(next_intent)
        status = k.run_start()
        self.assertEqual(status['anyraid_start_receipt']['startId'],
                         next_intent['startId'])

    def test_signed_start_protects_paused_ordinary_job(self):
        k = self.klippy
        self.pause_job(k, signed=False)
        next_intent = self.intent(taskId='task-2')
        with self.assertRaises(CommandError):
            k.submit(next_intent)
        self.assertEqual(k.status()['state'], 'paused')
        self.assertIsNone(k.status()['anyraid_start_receipt'])
        GCodeDispatch.run_script(k.gcode, 'CANCEL_PRINT')
        self.assertEqual(k.status()['state'], 'cancelled')
        k.submit(next_intent)
        self.assertIsNotNone(k.run_start()['anyraid_start_receipt'])

    def test_pause_before_or_during_start_blocks_next_signed_job(self):
        for stage in ('idle', 'event', 'prepare', 'scheduled'):
            with self.subTest(stage=stage):
                k = self.new_klippy()
                pause = self.install_pause_resume(k)
                commands = []
                k.gcode.run_script_from_command = commands.append
                first = self.intent(taskId=stage)
                if stage == 'idle':
                    GCodeDispatch.run_script(k.gcode, 'PAUSE')
                elif stage == 'scheduled':
                    k.submit(first)
                    k.reactor.paused = lambda: k.sd.work_timer(
                        k.reactor.monotonic())
                    GCodeDispatch.run_script(k.gcode, 'PAUSE')
                else:
                    issuer = k.sd.screen_start_receipt
                    prepare = issuer.prepare

                    def interrupt(*args):
                        prepared = prepare(*args)
                        if stage == 'event':
                            pause.send_pause_command()
                        else:
                            GCodeDispatch.run_script(k.gcode, 'PAUSE')
                        return prepared

                    with patch.object(issuer, 'prepare', interrupt):
                        with self.assertRaises(CommandError):
                            k.submit(first)
                self.assertTrue(pause.pause_command_sent)
                self.assertEqual(pause.is_paused, stage != 'event')
                self.assertEqual(k.status()['state'], 'standby')
                with self.assertRaises(CommandError):
                    k.submit(self.intent(taskId=stage + '-blocked'))
                if stage in ('prepare', 'scheduled'):
                    with self.assertRaises(CommandError):
                        GCodeDispatch.run_script(k.gcode, 'RESUME')
                    self.assertEqual(len(commands), 1)
                self.assertIsNone(k.sd.current_file)
                self.assertIsNone(k.sd.work_timer)
                self.assertIsNone(k.status()['anyraid_start_receipt'])
                self.assertEqual(k.dispatched, [])
                GCodeDispatch.run_script(k.gcode, 'CLEAR_PAUSE')
                k.submit(self.intent(taskId=stage + '-fresh'))
                self.assertIsNotNone(k.run_start()['anyraid_start_receipt'])
                self.assertEqual(k.dispatched, ['; original file'])

    def test_signed_pause_requires_saved_state_resume(self):
        k = self.klippy
        self.pause_job(k)
        pause = k.printer.objects['pause_resume']
        receipt = k.status()['anyraid_start_receipt']
        for command in ('M24', 'CLEAR_PAUSE'):
            with self.assertRaises(CommandError):
                GCodeDispatch.run_script(k.gcode, command)
        pause.send_resume_command()
        self.assertIsNone(k.sd.work_timer)
        self.assertEqual(k.status()['state'], 'paused')
        self.assertTrue(pause.is_paused)
        commands = []
        k.gcode.run_script_from_command = commands.append
        GCodeDispatch.run_script(k.gcode, 'RESUME')
        self.assertEqual(len(commands), 1)
        self.assertTrue(commands[0].startswith('RESTORE_GCODE_STATE '))
        k.run_start()
        self.assertEqual(k.dispatched, ['; first', '; last'])
        self.assertEqual(k.status()['anyraid_start_receipt'], receipt)

    def test_signed_pause_cancel_and_reset(self):
        for cancel in (True, False):
            k = self.new_klippy()
            self.pause_job(k)
            commands = []
            k.gcode.run_script_from_command = commands.append
            if cancel:
                GCodeDispatch.run_script(k.gcode, 'CANCEL_PRINT')
                self.assertEqual(k.status()['state'], 'cancelled')
            else:
                GCodeDispatch.run_script(k.gcode, 'SDCARD_RESET_FILE')
                with self.assertRaises(CommandError):
                    GCodeDispatch.run_script(k.gcode, 'RESUME')
                with self.assertRaises(CommandError):
                    k.submit(self.intent(taskId='blocked'))
                GCodeDispatch.run_script(k.gcode, 'CLEAR_PAUSE')
            self.assertEqual(commands, [])
            self.assertIsNone(k.sd.current_file)
            self.assertIsNone(k.sd.work_timer)
            self.assertEqual(k.dispatched, ['; first'])
            k.submit(self.intent(taskId='next-' + str(cancel)))
            self.assertIsNotNone(k.run_start()['anyraid_start_receipt'])

    def test_signed_m25_without_pause_resume(self):
        k = self.klippy
        self.pause_job(k, command='M25', install=False)
        GCodeDispatch.run_script(k.gcode, 'M24')
        k.run_start()
        self.assertEqual(k.status()['state'], 'complete')
        self.assertEqual(k.dispatched, ['; first', '; last'])

    def test_m25_signed_cancel_closes_snapshot_before_another_start(self):
        k = self.klippy
        self.pause_job(k, command='M25')
        previous = k.sd.current_file
        receipt = k.status()['anyraid_start_receipt']
        with self.assertRaises(CommandError):
            k.submit(self.intent(taskId='task-2'))
        GCodeDispatch.run_script(k.gcode, 'CANCEL_PRINT')
        self.assertTrue(previous.closed)
        self.assertIsNone(k.sd.current_file)
        self.assertEqual(k.status()['state'], 'cancelled')
        self.assertEqual(k.status()['anyraid_start_receipt'], receipt)
        self.assertEqual(k.print_updates[-1]['print_stats']['state'],
                         'cancelled')
        with self.assertRaises(CommandError):
            GCodeDispatch.run_script(k.gcode, 'M24')
        self.assertIsNone(k.sd.work_timer)
        self.assertEqual(k.dispatched, ['; first'])
        (self.gcode_dir / 'next.gcode').write_bytes(b'; next\n')
        GCodeDispatch.run_script(k.gcode,
                                 'SDCARD_PRINT_FILE FILENAME=next.gcode')
        self.assertIsNone(k.run_start()['anyraid_start_receipt'])
        self.assertEqual(k.dispatched, ['; first', '; next'])

    def test_ordinary_to_ordinary_selection_is_unchanged(self):
        (self.gcode_dir / 'next.gcode').write_bytes(b'; next\n')
        disabled = self.new_klippy(enabled=False)
        for k in (self.klippy, disabled):
            self.pause_job(k, signed=False)
            GCodeDispatch.run_script(k.gcode, 'M26 S0')
            self.assertEqual(k.sd.file_position, 0)
            GCodeDispatch.run_script(k.gcode, 'M23 next.gcode')
            GCodeDispatch.run_script(k.gcode, 'M24')
            k.run_start()
            self.assertEqual(k.dispatched, ['; first', '; next'])
            self.assertIsNone(k.status().get('anyraid_start_receipt'))
        self.assertNotIn('anyraid_start_receipt', disabled.status())

    def test_signed_m24_resumes_only_at_the_pause_position(self):
        k = self.klippy
        self.pause_job(k, command='M25')
        receipt = k.status()['anyraid_start_receipt']
        position = k.sd.file_position
        self.assertGreater(position, 0)
        with self.assertRaises(CommandError):
            GCodeDispatch.run_script(k.gcode, 'M26 S0')
        self.assertEqual(k.sd.file_position, position)
        commands = []
        k.gcode.run_script_from_command = commands.append
        GCodeDispatch.run_script(k.gcode, 'PAUSE')
        GCodeDispatch.run_script(k.gcode, 'RESUME')
        self.assertEqual(commands, [])
        self.assertIsNone(k.sd.work_timer)
        GCodeDispatch.run_script(k.gcode, 'M24')
        k.run_start()
        self.assertEqual(k.dispatched, ['; first', '; last'])
        self.assertEqual(k.status()['state'], 'complete')
        self.assertEqual(k.status()['anyraid_start_receipt'], receipt)

    def test_signed_error_cannot_be_restarted_with_m24(self):
        k = self.klippy
        k.submit(self.intent())
        k.sd.on_error_gcode = SimpleNamespace(render=lambda: '')

        def fail(line):
            if line:
                raise CommandError('Offline command failed')

        with patch.object(k.gcode, 'run_script', fail):
            k.run_start()
        receipt = k.status()['anyraid_start_receipt']
        self.assertIsNotNone(receipt)
        with self.assertRaises(CommandError):
            GCodeDispatch.run_script(k.gcode, 'M24')
        self.assertIsNone(k.sd.work_timer)
        self.assertEqual(k.status()['state'], 'error')
        self.assertEqual(k.status()['anyraid_start_receipt'], receipt)
        k.submit(self.intent(taskId='task-2'))
        self.assertNotEqual(k.run_start()['anyraid_start_receipt'], receipt)

    def test_pause_during_stream_wrapping_or_previous_close(self):
        # Use the actual I/O proxy without loading the native worker.
        with patch.dict(sys.modules, {'chelper': SimpleNamespace()}):
            from extras.aio_executor import WrapperAIO
        (self.gcode_dir / 'old.gcode').write_bytes(b'; old\n')
        for method in ('readable', 'tell', 'close'):
            with self.subTest(method=method):
                k = self.new_klippy()
                pause = self.install_pause_resume(k)
                executor = k.sd.executor
                executor.wrap_obj = lambda obj: WrapperAIO(executor, obj)

                def submit(fn, *args, **kwargs):
                    if (k.sd.preparing_screen_start
                            and fn.__name__ == method):
                        pause.send_pause_command()
                    return fn(*args, **kwargs)

                executor.submit = submit
                if method == 'close':
                    GCodeDispatch.run_script(k.gcode, 'M23 old.gcode')
                with self.assertRaises(CommandError):
                    k.submit(self.intent(taskId=method))
                self.assertTrue(pause.pause_command_sent)
                self.assertIsNone(k.sd.current_file)
                self.assertIsNone(k.sd.work_timer)
                self.assertIsNone(k.status()['anyraid_start_receipt'])
                self.assertEqual(k.dispatched, [])

    def test_selection_during_prepare_wins_but_is_not_a_paused_job(self):
        k = self.klippy
        (self.gcode_dir / 'next.gcode').write_bytes(b'; next\n')
        prepare = k.sd.screen_start_receipt.prepare

        def prepare_then_select(*args):
            prepared = prepare(*args)
            GCodeDispatch.run_script(k.gcode, 'M23 next.gcode')
            return prepared

        with patch.object(k.sd.screen_start_receipt, 'prepare',
                          prepare_then_select):
            with self.assertRaises(CommandError):
                k.submit(self.intent())
        self.assertEqual(k.status()['filename'], 'next.gcode')
        self.assertEqual(k.status()['state'], 'standby')
        self.assertIsNone(k.sd.work_timer)
        k.submit(self.intent(taskId='task-2'))
        self.assertIsNotNone(k.run_start()['anyraid_start_receipt'])
        self.assertEqual(k.dispatched, ['; original file'])

    def test_receipt_binds_executed_snapshot_and_ordinary_start_clears_it(self):
        import base64
        from libnacl.sign import Verifier

        intent = self.intent()
        self.klippy.submit(intent)
        self.assertIsNone(self.klippy.status()['anyraid_start_receipt'])
        self.assertEqual(self.klippy.sd.file_path(), str(self.path))
        self.path.write_bytes(b'; replacement at same path\n')
        status = self.klippy.run_start()
        receipt = status['anyraid_start_receipt']
        signature = base64.urlsafe_b64decode(receipt['signature'] + '==')
        fields = screen_start_receipt.RECEIPT_FIELDS
        self.assertEqual(set(receipt), set(fields) | {'signature'})
        self.assertEqual([receipt[key] for key in fields],
                         [intent[key] for key in fields])
        expected = b'screen-history-start-receipt-v1\0' + json.dumps(
            [intent[key] for key in fields], ensure_ascii=False,
            separators=(',', ':')).encode()
        self.assertEqual(Verifier(self.issuer.hex_vk()).verify(
            signature + expected), expected)
        updates = [update['print_stats']
                   for update in self.klippy.print_updates]
        printing = [update for update in updates
                    if update.get('state') == 'printing']
        self.assertEqual(len(printing), 1)
        self.assertEqual(printing[0]['anyraid_start_receipt'], receipt)
        self.assertEqual(self.klippy.dispatched, ['; original file'])
        gcmd = SimpleNamespace(get=lambda _: self.filename,
                               respond_raw=lambda _: None)
        self.klippy.sd.cmd_SDCARD_PRINT_FILE(gcmd)
        self.assertIsNone(self.klippy.run_start()['anyraid_start_receipt'])
        self.assertEqual(self.klippy.dispatched[-1],
                         '; replacement at same path')

    def test_replay_rejected_across_instances_for_both_unique_keys(self):
        intent = self.intent()
        self.klippy.submit(intent)
        self.klippy.run_start()
        self.klippy.close()
        restarted = self.new_klippy()
        for replay in (intent,
                       self.intent(startId=intent['startId'], taskId='task-2'),
                       self.intent()):
            with self.assertRaises(CommandError):
                restarted.submit(replay)
            self.assertIsNone(restarted.sd.work_timer)

    def test_invalid_intents_cannot_select_a_file(self):
        tampered = self.intent()
        tampered['taskId'] = 'changed'
        link = self.gcode_dir / 'external'
        link.symlink_to(self.state_dir, target_is_directory=True)
        file_link = self.gcode_dir / 'symlink.gcode'
        file_link.symlink_to(self.path)
        fifo = self.gcode_dir / 'fifo.gcode'
        os.mkfifo(fifo)
        for intent in (tampered, self.intent(filename='../sample.gcode'),
                       self.intent(filename='external/sample.gcode'),
                       self.intent(filename='symlink.gcode'),
                       self.intent(filename='fifo.gcode'),
                       self.intent(fileSha256='00' * 32),
                       self.intent(expiresAt=int(time.time()) - 1)):
            with self.assertRaises(CommandError):
                self.klippy.submit(intent)
            self.assertIsNone(self.klippy.sd.current_file)
            self.assertIsNone(self.klippy.sd.work_timer)

    def test_disabled_replaced_busy_and_unready_paths(self):
        with self.assertRaises(CommandError):
            self.new_klippy(enabled=False).submit(self.intent())
        with self.assertRaises(WebRequestError):
            self.klippy.request_script(
                script='ignore', anyraid_start_intent=self.intent())
        self.klippy.request_script(script='standard script')
        self.assertEqual(self.klippy.dispatched, ['standard script'])
        handler = self.klippy.gcode.register_command('SDCARD_PRINT_FILE', None)
        self.klippy.gcode.register_command('SDCARD_PRINT_FILE', lambda _: None)
        with self.assertRaises(CommandError):
            self.klippy.submit(self.intent())
        self.klippy.gcode.gcode_handlers['SDCARD_PRINT_FILE'] = \
            handler
        self.klippy.sd.work_timer = object()
        with self.assertRaises(CommandError):
            self.klippy.submit(self.intent())
        self.klippy.sd.work_timer = None
        self.klippy.gcode._handle_shutdown()
        with self.assertRaises(CommandError):
            self.klippy.submit(self.intent())

    def test_expired_and_aborted_before_first_read_emit_no_receipt(self):
        intent = self.intent()
        self.klippy.submit(intent)
        with patch.object(screen_start_receipt.time, 'time',
                          return_value=intent['expiresAt']):
            self.assertIsNone(self.klippy.run_start())
        self.klippy.submit(self.intent(taskId='task-2'))
        self.klippy.sd.must_pause_work = True
        self.assertIsNone(self.klippy.run_start())
        self.assertIsNone(self.klippy.status()['anyraid_start_receipt'])
        self.assertIsNone(self.klippy.sd.current_file)
        self.assertEqual(self.klippy.dispatched, [])

    def test_cancel_during_prepare_prevents_later_start(self):
        pause = self.install_pause_resume(self.klippy)
        prepare = self.klippy.sd.screen_start_receipt.prepare

        def prepare_then_cancel(*args):
            prepared = prepare(*args)
            pause.cmd_CANCEL_PRINT(SimpleNamespace(respond_info=lambda _: None))
            return prepared

        with patch.object(self.klippy.sd.screen_start_receipt, 'prepare',
                          prepare_then_cancel):
            with self.assertRaises(CommandError):
                self.klippy.submit(self.intent())
        self.assertIsNone(self.klippy.sd.work_timer)
        self.assertIsNone(self.klippy.sd.current_file)

    def test_missing_or_replaced_ledger_fails_closed_during_process(self):
        database = self.klippy.sd.screen_start_receipt.database
        saved = database.with_suffix('.saved')
        database.rename(saved)
        with self.assertRaises(CommandError):
            self.klippy.submit(self.intent())
        database.write_bytes(saved.read_bytes())
        with self.assertRaises(CommandError):
            self.klippy.submit(self.intent())
        self.assertIsNone(self.klippy.sd.work_timer)


if __name__ == '__main__':
    unittest.main()
