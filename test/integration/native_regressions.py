#!/usr/bin/env python3
"""Run native review regressions against exact locally built daemon bytes.

Usage: native_regressions.py [OPTION ...] BUILDER_IMAGE BUILD_TREE SCRATCH [CASE ...]
The image must supply the matching libtorrent ABI and a C++ compiler. Each case
runs in a disposable network-isolated container; no public trackers are used.

Without CASE arguments every case that needs no test cut runs. Options:
  --cuts          also run the cases that need a build configured with
                  --enable-rr-migration-test-cuts (the CUTS table below)
  --ninep         emulate WSL drvfs over 9p: a seccomp profile makes every
                  flagged renameat2 fail with EINVAL
  --prefix=NAME   container name prefix (default rr-remediation-)
  --label=K=V     extra container label; may repeat
"""
import datetime
import hashlib
import json
import os
import re
import pathlib
import socket
import subprocess
import sys
import time
import traceback
import uuid
import xmlrpc.client


def encode(value):
    if isinstance(value, int):
        return b'i' + str(value).encode() + b'e'
    if isinstance(value, (str, bytes)):
        value = value.encode() if isinstance(value, str) else value
        return str(len(value)).encode() + b':' + value
    if isinstance(value, list):
        return b'l' + b''.join(map(encode, value)) + b'e'
    return b'd' + b''.join(encode(k) + encode(v) for k, v in sorted(value.items())) + b'e'


def docker(*args, check=True):
    return subprocess.run(['docker', *args], check=check, capture_output=True, text=True, timeout=65)


SETTINGS = {'prefix': 'rr-remediation-', 'labels': [], 'seccomp': ''}
# The one list of cases that need a test-cut build, with the RR_MIG_TEST_CUT
# each sets. Only --cuts (or naming the case) runs them.
CUTS = {'erasedata-crash-prepared': 'erasedata-after-prepare',
        'erasedata-crash-before-erase': 'erasedata-before-erase',
        'erasedata-crash-after-erase': 'erasedata-after-erase',
        'move-sync-failure': 'move-directory-sync-failed',
        'move-publish-before': 'before-move-record-publication',
        'move-publish-after': 'after-move-record-publication',
        'move-finish-crash': 'after-move-finish',
        'move-claim-crash': 'after-stop-claim-publication',
        'move-supersede-crash': 'after-stop-claim-publication',
        'samehash-prepared-prior': 'after-samehash-prepared',
        'samehash-prepared-foreign': 'after-samehash-prepared',
        'owner-cut-before': 'before-owner-ordinary',
        'owner-cut-after': 'after-owner-ordinary',
        'owner-cut-retry': 'before-owner-ordinary-throw',
        'shutdown-early-save': 'after-shutdown-session-save',
        'shutdown-hook-save': 'after-shutdown-session-save',
        'captured-remove': 'after-capture-intent-throw',
        'defer-crash': 'after-original-defer',
        'owner-tombstone-cut': 'after-owner-tombstone-receipts',
        'defer-late-failure-cut': 'after-finalize-prune-throw',
        'capture-crash-intent': 'after-capture-intent',
        'capture-crash-quiesced': 'after-capture-quiesced',
        'session-save-overlap-held': 'slow-session-save',
        **{'rename-' + error: 'rename-noreplace-' + error
           for error in ('einval', 'enosys', 'eopnotsupp')}}
# Flagged renameat2 fails with EINVAL, as WSL drvfs over 9p answers it.
NINEP_SECCOMP = {'defaultAction': 'SCMP_ACT_ALLOW', 'syscalls': [{
    'names': ['renameat2'], 'action': 'SCMP_ACT_ERRNO', 'errnoRet': 22,
    'args': [{'index': 4, 'value': 0, 'op': 'SCMP_CMP_NE'}]}]}


def container_options():
    return [option for label in SETTINGS['labels'] for option in ('--label', label)]


class Daemon:
    def __init__(self, image, tree, scratch, case):
        self.image, self.tree = image, pathlib.Path(tree).resolve()
        self.name = SETTINGS['prefix'] + uuid.uuid4().hex[:12]
        self.cut = CUTS.get(case, '')
        self.environment = {}
        self.options = []  # Extra docker run options, such as a tmpfs session.
        self.seccomp = SETTINGS['seccomp']  # A case may replace the profile.
        self.supervised = False
        self.directory = pathlib.Path(scratch).resolve() / (case + '-' + uuid.uuid4().hex[:8])
        self.directory.mkdir(mode=0o755, parents=True)
        self.session = self.directory / '.session'
        self.session.mkdir(mode=0o2700)
        self.session.chmod(0o2700)  # mkdir(2) may discard setgid from its mode argument.
        assert self.session.stat().st_mode & 0o7777 == 0o2700
        (self.directory / 'dl').mkdir()
        self.socket = self.directory / 'rtorrent.sock'
        (self.directory / 'test.rc').write_text('\n'.join([
            'system.daemon.set=true', 'session.path.set=/data/.session',
            'directory.default.set=/data/dl', 'network.scgi.open_local=/data/rtorrent.sock',
            'network.listen.port.range.set=45561-45561', 'network.block.ipv6.set=no',
            'dht.mode.set=disable', 'protocol.pex.set=no', 'trackers.use_udp.set=no',
            'log.open_file.flush="native",/data/native.log', 'log.add_output="errors","native"',
            'log.add_output="torrent_events","native"', '']))

    def start(self):
        self.run()
        self.wait(lambda: self.call('system.pid') > 0, 'SCGI readiness')

    def run(self):
        self.socket.unlink(missing_ok=True)
        (self.session / 'rtorrent.lock').unlink(missing_ok=True)
        seccomp = ['--security-opt', 'seccomp=' + self.seccomp] if self.seccomp else []
        docker('run', '-d', '--pull=never', '--name', self.name, '--network', 'none',
               *container_options(), *seccomp,
               '--stop-timeout', '60', '--user', f'{os.getuid()}:{os.getgid()}', '-e', 'HOME=/tmp',
               '-e', 'RR_MIG_TEST_CUT=' + self.cut,
               *[option for key, value in self.environment.items() for option in ('-e', key + '=' + value)],
               *self.options,
               '-v', str(self.tree) + ':/w:ro', '-v', str(self.directory) + ':/data',
               *(['--entrypoint', '/bin/sh', self.image, '-c', 'while :; do sleep 3600; done']
                 if self.supervised else ['--entrypoint', '/w/src/rtorrent', self.image, '-n', '-o', 'import=/data/test.rc']))
        if self.supervised:
            docker('exec', '-d', self.name, '/w/src/rtorrent', '-n', '-o', 'import=/data/test.rc')

    def stop(self, kill=False):
        result = docker('kill' if kill else 'stop', *([] if kill else ['-t', '60']), self.name)
        if not kill:
            assert docker('inspect', '-f', '{{.State.ExitCode}}', self.name).stdout.strip() == '0', result
        docker('rm', self.name)

    def call(self, method, *args):
        body = xmlrpc.client.dumps(args, methodname=method).encode()
        headers = (b'CONTENT_LENGTH\0' + str(len(body)).encode() +
                   b'\0SCGI\0' + b'1\0REQUEST_METHOD\0POST\0REQUEST_URI\0/RPC2\0')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(20)
            # Linux sun_path holds only 107 bytes; a relative socket name keeps
            # arbitrary workspace prefixes outside that limit.
            conn.connect(os.path.relpath(self.socket))
            conn.sendall(str(len(headers)).encode() + b':' + headers + b',' + body)
            parts = []
            while chunk := conn.recv(65536):
                parts.append(chunk)
        response = b''.join(parts)
        beginning = response.find(b'<?xml')
        if beginning < 0:
            raise RuntimeError('SCGI response lacks XML: ' + repr(response[:100]))
        return xmlrpc.client.loads(response[beginning:])[0][0]

    def wait(self, predicate, description, timeout=30):
        end = time.monotonic() + timeout
        last_error = ''
        while time.monotonic() < end:
            try:
                if predicate():
                    return
            except (OSError, xmlrpc.client.Fault, RuntimeError) as error:
                last_error = repr(error)
            time.sleep(.1)
        raise AssertionError('timeout: ' + description + '; last error: ' + last_error)

    def fixture(self, name, start=True, multi=False):
        info = fixture_info(name, multi)
        raw = encode({'info': info})
        hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
        (self.directory / (name + '.torrent')).write_bytes(raw)
        self.call('load.start' if start else 'load.normal', '', '/data/' + name + '.torrent')
        self.wait(lambda: self.call('d.hash', hash_) == hash_, 'load ' + name)
        return hash_

    def begin(self, hash_):
        marker = self.call('d.retrackers.begin_original', hash_, self.call('d.local_id', hash_),
                           '0' * 64, str(self.call('d.state', hash_)))
        return marker.rsplit(':', 1)[1], self.call('d.incarnation', hash_)


def hash_status_after_repair(daemon):
    # Real full-hash failure and repair own only these exact native diagnoses.
    owned = 'Download registered as completed, but hash check returned unfinished chunks.'
    failures = ((3, owned), (2, 'Hash check on download completion found bad chunks.'),
                (4, 'Hash check completed but the "hashing" variable is in an invalid state.'))
    name = 'hash-status-after-repair'
    payload = daemon.directory / 'dl' / name
    payload.write_bytes(b'xxxxxxxx')
    h = daemon.fixture(name)
    daemon.wait(lambda: daemon.call('d.complete', h) == 1, 'complete hash-status fixture')
    for event, command in (
            ('hash_done', 'd.custom.set=hash-status-observed,done'),
            ('hash_queued', 'd.custom.set=hash-status-queued,$d.message='),
            ('hash_final_failed', 'd.custom.set=hash-status-final-failed,yes'),
            ('finished', 'd.custom.set=hash-status-finished,yes')):
        daemon.call('method.set_key', '', 'event.download.' + event, 'review-hash-status', command)

    def rehash(complete, message, active=False, mode=None):
        before = daemon.call('d.message', h)
        daemon.call('d.custom.set', h, 'hash-status-observed', '')
        daemon.call('d.custom.set', h, 'hash-status-finished', '')
        if mode is None:
            daemon.call('d.check_hash', h)
        else:
            daemon.call('d.multicall2', '', 'main', 'd.check_hash=', 'd.hashing.set=' + str(mode))
        key, value = ('hash-status-finished', 'yes') if mode == 2 else ('hash-status-observed', 'done')
        daemon.wait(lambda: daemon.call('d.custom', h, key) == value, 'attested full hash completion')
        methods = ('d.complete', 'd.hashing', 'd.completed_chunks', 'd.size_chunks',
                   'd.is_hash_checked', 'd.chunks_hashed', 'd.state', 'd.is_active', 'd.message')
        result = {key: daemon.call(key, h) for key in methods}
        print('HASH_STATUS', result, flush=True)
        assert result['d.complete'] == complete and result['d.hashing'] == 0, result
        assert result['d.completed_chunks'] == (result['d.size_chunks'] if complete else 0), result
        assert result['d.is_active'] == int(active), result
        if not active:
            assert result['d.is_hash_checked'] == 1, result
            assert result['d.chunks_hashed'] == result['d.size_chunks'], result
        assert daemon.call('d.custom', h, 'hash-status-queued') == before, 'hash start discarded diagnostic'
        assert result['d.message'] == message, 'successful full rehash retained owned stale error or changed unrelated text: ' + repr(result)

    payload.write_bytes(b'yyyyyyyy')
    rehash(0, owned)
    # A completed hash pass with still-bad data does not retire the diagnosis.
    rehash(0, owned)
    payload.write_bytes(b'xxxxxxxx')
    rehash(1, '')

    def native_failure(mode, message):
        payload.write_bytes(b'yyyyyyyy')
        daemon.call('d.custom.set', h, 'hash-status-final-failed', '')
        # Select the public hashing mode atomically before async completion.
        # This exercises native emission, not a natural peer-transfer finish.
        daemon.call('d.multicall2', '', 'main', 'd.check_hash=', 'd.hashing.set=' + str(mode))
        daemon.wait(lambda: daemon.call('d.message', h) == message, 'native static hash diagnostic')
        assert daemon.call('d.is_hash_checked', h) == 1
        assert daemon.call('d.chunks_hashed', h) == daemon.call('d.size_chunks', h)
        assert daemon.call('d.completed_chunks', h) == 0
        if mode == 2:
            assert daemon.call('d.custom', h, 'hash-status-final-failed') == 'yes'

    for failure_mode, message in failures:
        for success_mode in (1, 2, 3):
            native_failure(failure_mode, message)
            payload.write_bytes(b'xxxxxxxx')
            rehash(1, '', mode=success_mode)

    # These are independent diagnostic texts, not Move/retrackers job fixtures.
    controls = ('User diagnostic: preserve my message',
                'autotools: move cancelled: superseded-by-user',
                'retrackers: enqueue refused: session-storage-failed; repair session storage and run tools/retrackers-apply-existing.php',
                *(message + ' Independent detail' for _, message in failures))
    for message in controls:
        payload.write_bytes(b'yyyyyyyy')
        rehash(0, owned)
        daemon.call('d.message.set', h, message)
        assert daemon.call('d.message', h) == message, 'diagnostic text control must be independently visible'
        payload.write_bytes(b'xxxxxxxx')
        for success_mode in (1, 2, 3):
            rehash(1, message, mode=success_mode)
    # Even complete data cannot make a newly invalid hashing mode successful.
    daemon.call('d.multicall2', '', 'main', 'd.check_hash=', 'd.hashing.set=4')
    daemon.wait(lambda: daemon.call('d.message', h) == failures[2][1], 'new invalid hashing diagnosis')
    assert daemon.call('d.completed_chunks', h) == daemon.call('d.size_chunks', h)
    daemon.call('d.message.set', h, controls[0])
    daemon.call('d.start', h)
    daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'active repaired download')
    rehash(1, controls[0], active=True)


def stop_cat(daemon):
    hash_ = daemon.fixture('stop-cat')
    result = daemon.call('d.multicall2', '', 'main', 'cat="$d.stop=",MARK')
    assert result == [['MARK']], result


def claim_restart(daemon):
    for operation in ('d.stop', 'd.pause'):
        hash_ = daemon.fixture('restart-' + operation.replace('.', '-'))
        daemon.begin(hash_)
        daemon.call(operation, hash_)
        daemon.call('session.save')
        daemon.call('d.start', hash_)
        daemon.call('session.save')
        assert daemon.call('d.state', hash_) == 1
        daemon.stop()
        daemon.start()
        assert daemon.call('d.state', hash_) == 1, operation + ': saved Start lost after restart'


def claim_finish(daemon):
    hash_ = daemon.fixture('finish-after-start')
    tx, incarnation = daemon.begin(hash_)
    daemon.call('d.stop', hash_)
    daemon.call('d.start', hash_)
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    assert daemon.call('d.state', hash_) == 1
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == ''
    daemon.call('d.erase', hash_)
    assert not daemon.call('d.multicall2', '', 'main', 'd.hash=')


def owner_finalize(daemon):
    hash_ = daemon.fixture('owner-finalize')
    raw = (daemon.directory / 'owner-finalize.torrent').read_bytes()
    tx, incarnation = daemon.begin(hash_)
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    pointer = daemon.session / '.retrackers-migration' / (hash_ + '.owner.current')
    assert pointer.read_text().startswith('ordinary:'), pointer.read_text()
    before = sorted((daemon.session / '.retrackers-migration').iterdir())
    daemon.call('d.custom.set', hash_, 'after-finalize', 'kept')
    daemon.call('session.save')
    assert sorted((daemon.session / '.retrackers-migration').iterdir()) == before
    daemon.stop()
    daemon.start()
    assert daemon.call('d.custom', hash_, 'after-finalize') == 'kept'
    assert pointer.read_text().startswith('ordinary:')
    daemon.call('d.erase', hash_)
    # A batch shortly after the erase retires the owner's tombstone and
    # finalized receipt once the ordinary triple is durably gone, so erased
    # hashes do not accumulate.
    journal = daemon.session / '.retrackers-migration'
    try:
        daemon.wait(lambda: not any(x.name.startswith(hash_) for x in journal.iterdir()),
                    'erased owner retirement batch', timeout=10)
    except AssertionError:
        left = sorted(x.name for x in journal.iterdir() if x.name.startswith(hash_))
        raise AssertionError('erased owner state kept: ' + repr(left))
    assert not (daemon.session / '.rutorrent-stop-intents' / hash_).exists(), 'stop intent kept'
    daemon.stop()
    daemon.start()
    assert not daemon.call('d.multicall2', '', 'main', 'd.hash='), 'retired owner resurrected'
    # The same metainfo can return and finish a fresh claim.
    daemon.call('load.raw_start', '', xmlrpc.client.Binary(raw))
    daemon.wait(lambda: daemon.call('d.hash', hash_) == hash_, 're-added owner')
    tx, incarnation = daemon.begin(hash_)
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    assert pointer.read_text().startswith('ordinary:'), pointer.read_text()


def startup_hold_visible(daemon):
    # A daemon without a UI shows only its log files: a startup hold names its
    # hash and reason in the error log, not just in the UI log buffer.
    hash_ = daemon.fixture('startup-hold')
    tx, incarnation = daemon.begin(hash_)
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    daemon.stop()
    receipt = daemon.session / '.retrackers-migration' / (hash_ + '.finalized.receipt')
    receipt.write_text('finalized:malformed\n')
    daemon.start()
    log = (daemon.directory / 'native.log').read_text()
    assert 'RR finalized owner held: ' + hash_ + ': ' in log, log[-2000:]


def owner_tombstone_cut(daemon):
    # A crash after the finalized receipt went, before the tombstone did,
    # leaves a tombstone alone; the next startup completes the retirement.
    hash_ = daemon.fixture('owner-tombstone')
    tx, incarnation = daemon.begin(hash_)
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    journal = daemon.session / '.retrackers-migration'
    pointer = journal / (hash_ + '.owner.current')
    receipt = journal / (hash_ + '.finalized.receipt')
    try:
        daemon.call('d.erase', hash_)
    except (OSError, RuntimeError):
        pass
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                'tombstone retirement cut')
    assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '137'
    docker('rm', daemon.name)
    assert not receipt.exists() and pointer.read_text().startswith('retired:')
    daemon.cut = ''
    daemon.start()
    assert not daemon.call('d.multicall2', '', 'main', 'd.hash='), 'retired owner resurrected'
    left = sorted(x.name for x in journal.iterdir() if x.name.startswith(hash_))
    assert not left, 'interrupted tombstone retirement left: ' + repr(left)
    assert daemon.call('system.retrackers.status', '', hash_) == 'none'


def owner_tombstone_startup(daemon):
    # Tombstones that older daemons left for erased owners, and pointers of
    # ordinary owners without a triple, are retired at startup; a tombstone
    # whose hash another journal entry still names stays.
    journal = daemon.session / '.retrackers-migration'
    daemon.stop()

    def tombstone(hash_, extra=None):
        incarnation, tx = uuid.uuid4().hex, uuid.uuid4().hex
        files = {hash_ + '.owner.current': f'retired:{hash_}:{incarnation}\n',
                 hash_ + '.owner.' + incarnation + '.late.receipt': 'stale backup\n'}
        if extra:
            files[hash_ + extra[0]] = extra[1]
        else:
            files[hash_ + '.finalized.receipt'] = f'finalized:{hash_}:{tx}:{incarnation}\n'
        for name, text in files.items():
            (journal / name).write_text(text)
            (journal / name).chmod(0o600)
        return sorted(files)

    erased = [hashlib.sha1(str(index).encode()).hexdigest().upper() for index in range(3)]
    for hash_ in erased:
        tombstone(hash_)
    # An ordinary owner whose triple is gone is not loaded and owes nothing.
    orphan = hashlib.sha1(b'orphan').hexdigest().upper()
    for name in tombstone(orphan):
        if name.endswith('.owner.current'):
            text = (journal / name).read_text().replace('retired:', 'ordinary:', 1)
            (journal / name).write_text(text)
    erased.append(orphan)
    # A successor reservation still names this hash: its tombstone stays.
    kept_hash = hashlib.sha1(b'kept').hexdigest().upper()
    kept = tombstone(kept_hash, ('.target', erased[0] + '\n'))
    daemon.start()
    left = sorted(x.name for x in journal.iterdir() if x.name[:40] in erased)
    assert not left, 'erased owner tombstones survived startup: ' + repr(left)
    assert sorted(x.name for x in journal.iterdir() if x.name.startswith(kept_hash)) == kept


def compile_fixture(daemon, source, output, libraries=''):
    path = pathlib.Path(__file__).with_name(source)
    docker('run', '--rm', '--pull=never', '--network', 'none',
           '--name', SETTINGS['prefix'] + 'compile-' + uuid.uuid4().hex[:8], *container_options(),
           '--user', f'{os.getuid()}:{os.getgid()}', '-v', str(path) + ':/fixture.cc:ro',
           '-v', str(daemon.directory) + ':/data', '--entrypoint', '/bin/sh', daemon.image,
           '-c', 'g++ -std=c++20 -Wall -Wextra -Werror /fixture.cc ' + libraries + ' -o /data/' + output)


def compile_peer(daemon):
    compile_fixture(daemon, 'metadata-peer.cc', 'metadata-peer', '-lcrypto')


def metadata_start(daemon):
    compile_peer(daemon)
    for index, (declared, stop_event) in enumerate(((0, None), (1, None),
                                                  (1, 'event.download.closed'),
                                                  (1, 'event.download.erased'))):
        name = 'metadata-' + str(index)
        info = {'length': 8, 'name': name, 'piece length': 16384,
                'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
        hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
        (daemon.directory / (name + '.info')).write_bytes(encode(info))
        daemon.call('load.start' if declared else 'load.normal', '', 'magnet:?xt=urn:btih:' + hash_)
        daemon.wait(lambda: daemon.call('d.is_meta', hash_) == 1, 'metadata placeholder')
        if not declared:
            daemon.call('d.start', hash_)
        if stop_event:
            daemon.call('method.set_key', '', stop_event, 'review-stop', 'd.stop=')
        port = 45562 + index
        docker('exec', '-d', daemon.name, '/data/metadata-peer', '/data/' + name + '.info',
               str(port), '/data/' + name + '.ready')
        daemon.wait(lambda: (daemon.directory / (name + '.ready')).exists(), 'local metadata peer')
        daemon.call('add_peer', hash_, '127.0.0.1:' + str(port))
        daemon.wait(lambda: daemon.call('d.is_meta', hash_) == 0, 'metadata conversion')
        if stop_event:
            daemon.call('method.set_key', '', stop_event, 'review-stop')
        expected = int(bool(declared and not stop_event))
        assert daemon.call('d.state', hash_) == expected, (declared, stop_event)
        if not expected:
            assert daemon.call('d.is_active', hash_) == 0
            assert not (daemon.directory / 'dl' / name).exists(), 'service magnet created payload'
        daemon.call('session.save')
        daemon.stop()
        daemon.start()
        assert daemon.call('d.state', hash_) == expected


def metadata_restart(daemon):
    compile_peer(daemon)
    for index, declared in enumerate((1, 0)):
        name = 'metadata-restart-' + str(index)
        info = {'length': 8, 'name': name, 'piece length': 16384,
                'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
        hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
        (daemon.directory / (name + '.info')).write_bytes(encode(info))
        daemon.call('load.start' if declared else 'load.normal', '', 'magnet:?xt=urn:btih:' + hash_)
        daemon.wait(lambda: daemon.call('d.is_meta', hash_) == 1, 'pending placeholder')
        if not declared:
            daemon.call('d.start', hash_)
        daemon.call('session.save')
        daemon.stop()
        daemon.start()
        assert daemon.call('d.is_meta', hash_) == 1
        assert daemon.call('d.state', hash_) == 1
        port = 45570 + index
        docker('exec', '-d', daemon.name, '/data/metadata-peer', '/data/' + name + '.info',
               str(port), '/data/' + name + '.ready')
        daemon.wait(lambda: (daemon.directory / (name + '.ready')).exists(), 'local restarted metadata peer')
        daemon.call('add_peer', hash_, '127.0.0.1:' + str(port))
        daemon.wait(lambda: daemon.call('d.is_meta', hash_) == 0, 'metadata conversion after restart')
        assert daemon.call('d.state', hash_) == declared, 'declared metadata start lost after restart'
        if not declared:
            assert daemon.call('d.is_active', hash_) == 0
            assert not (daemon.directory / 'dl' / name).exists()


def metadata_marker_refusal(daemon):
    # download_add() refuses external metadata that carries the internal
    # meta-download marker (libtorrent c13286492), whatever its value. The
    # placeholder of a magnet whose finished metadata is refused stays,
    # stopped, with the reason.
    compile_peer(daemon)
    for marker in (0, 1):
        name, port = 'metadata-marker-%d' % marker, str(45574 + marker)
        info = {'length': 8, 'meta_download': marker, 'name': name, 'piece length': 16384,
                'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
        hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
        (daemon.directory / (name + '.info')).write_bytes(encode(info))
        daemon.call('load.start', '', 'magnet:?xt=urn:btih:' + hash_)
        daemon.wait(lambda: daemon.call('d.is_meta', hash_) == 1, 'metadata placeholder')
        docker('exec', '-d', daemon.name, '/data/metadata-peer', '/data/' + name + '.info',
               port, '/data/' + name + '.ready')
        daemon.wait(lambda: (daemon.directory / (name + '.ready')).exists(), 'local metadata peer')
        daemon.call('add_peer', hash_, '127.0.0.1:' + port)
        reason = 'Metadata replacement held: Metadata carries the internal meta-download marker.'
        logged = (daemon.directory / 'native.log').read_text().count(reason)
        daemon.wait(lambda: daemon.call('d.message', hash_) == reason, 'visible marker refusal')
        assert daemon.call('d.is_meta', hash_) == 1 and daemon.call('d.state', hash_) == 0
        assert (daemon.directory / 'native.log').read_text().count(reason) > logged
        daemon.call('session.save')
        daemon.stop()
        daemon.start()
        assert daemon.call('d.is_meta', hash_) == 1, 'held placeholder lost after restart'
        assert daemon.call('d.state', hash_) == 0
        daemon.call('d.start', hash_)
        daemon.wait(lambda: daemon.call('d.message', hash_) == reason and daemon.call('d.state', hash_) == 0,
                    'marker refusal visible again on a restarted retry')
        daemon.call('d.erase', hash_)
        assert daemon.call('d.multicall2', '', 'main', 'd.hash=') == []


def stale_counter(daemon):
    hash_ = daemon.fixture('counter-baseline')
    metainfo = (daemon.directory / 'counter-baseline.torrent').read_bytes()
    daemon.call('d.stop', hash_)
    daemon.call('d.start', hash_)
    daemon.call('d.erase', hash_)
    journal = daemon.session / '.rutorrent-stop-intents' / hash_
    assert not journal.exists()
    journal.write_bytes(b'0000000000000008\n')
    journal.chmod(0o600)
    fresh = daemon.directory / 'counter-fresh.torrent'
    fresh.write_bytes(metainfo)
    daemon.call('load.start', '', '/data/counter-fresh.torrent')
    daemon.wait(lambda: daemon.call('d.hash', hash_) == hash_, 'fresh same-hash load')
    assert daemon.call('d.state', hash_) == 1
    daemon.call('session.save')
    daemon.stop()
    daemon.start()
    assert daemon.call('d.state', hash_) == 1


def hash_done_unsafe_path(daemon):
    # The hash_done() of a started download finds the session path, the
    # retrackers journal or a stop claim unsafe. The refusal is visible, and a
    # start after the repair retires it.
    ancestor = move_session_below_ancestor(daemon)
    daemon.start()
    names = ('rehashed', 'journaled', 'claimed', 'neighbour')
    for name in names:
        (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    hash_, journaled, claimed, neighbour = (daemon.fixture(name) for name in names)
    journal = daemon.session / '.retrackers-migration'
    journal.mkdir(mode=0o700, exist_ok=True)
    claim = daemon.session / '.rutorrent-stop-intents' / (claimed + '.claim')
    claim.parent.mkdir(mode=0o700, exist_ok=True)

    def refuse_then_repair(target, hook, damage, repair, reason):
        daemon.wait(lambda: daemon.call('d.is_active', target) == daemon.call('d.is_active', neighbour) == 1, 'started')
        # The hook holds the main thread after the hashing walk has admitted the
        # download, so only its later hash_done() sees the damage.
        daemon.call('method.set_key', '', 'event.download.opened', 'hold', blocking_hook(daemon, hook))
        daemon.call('d.check_hash', target)
        wait_file(daemon, hook + '-held')
        damage()
        (daemon.directory / (hook + '-go')).touch()
        daemon.wait(lambda: reason in daemon.call('d.message', target), 'visible hash_done refusal')
        log = (daemon.directory / 'native.log').read_text().splitlines()
        assert any('could not resume download : ' in line and reason in line for line in log), 'not logged as a failed start'
        assert daemon.call('d.is_active', target) == 0
        assert daemon.call('d.is_active', neighbour) == 1
        repair()
        daemon.call('method.set_key', '', 'event.download.opened', 'hold')
        daemon.call('d.resume', target)
        daemon.wait(lambda: daemon.call('d.is_active', target) == 1, 'resume after the repair')
        assert daemon.call('d.message', target) == '', 'the refusal outlived the repair'

    refuse_then_repair(hash_, 'rehash', lambda: ancestor.chmod(0o777), lambda: ancestor.chmod(0o755),
                       '/data/ancestor')
    refuse_then_repair(journaled, 'journal', lambda: journal.chmod(0o755), lambda: journal.chmod(0o700),
                       'RR migration journal directory has unsafe ownership or mode')
    refuse_then_repair(claimed, 'claim', lambda: claim.write_bytes(bytes(50)), claim.unlink,
                       'unsafe stop claim file')


def start_preflight(daemon):
    # d.start, d.try_start and d.resume share one preflight: each refuses with
    # a fault, and starts nothing, while the retrackers journal cannot be read
    # or a Stop claim holds the download.
    hash_ = daemon.fixture('start-preflight', start=False)
    journal = daemon.session / '.retrackers-migration'
    journal.mkdir(mode=0o700, exist_ok=True)

    def refused(reason):
        for method in ('d.start', 'd.try_start', 'd.resume'):
            expect_fault(lambda: daemon.call(method, hash_), reason)
            assert [daemon.call(m, hash_) for m in ('d.state', 'd.is_active', 'd.message')] == [0, 0, '']

    journal.chmod(0o755)
    refused('RR migration journal directory has unsafe ownership or mode')
    journal.chmod(0o700)
    job = 'e' * 32
    claim = daemon.call('d.stop_close_claim', hash_, job).split('|')[0]
    refused('stop claim: download is reserved for a file operation')
    assert daemon.call('d.release_stop_close_claim', hash_, claim) == 1
    assert daemon.call('d.ack_stop_close_claim', hash_, job) == 1
    daemon.call('d.start', hash_)
    daemon.wait(lambda: daemon.call('d.is_active', hash_) == 1, 'start after the repair')


def unsafe_async_path(daemon):
    daemon.stop()
    ancestor = daemon.directory / 'ancestor'
    ancestor.mkdir(mode=0o755)
    daemon.session.rename(ancestor / '.session')
    daemon.session = ancestor / '.session'
    rc = daemon.directory / 'test.rc'
    rc.write_text(rc.read_text().replace('session.path.set=/data/.session',
                                         'session.path.set=/data/ancestor/.session'))
    daemon.start()
    unrelated = daemon.fixture('unrelated')
    ancestor.chmod(0o777)
    # The actor is a different Unix UID; same-UID processes remain trusted.
    untrusted = 1001 if os.getuid() != 1001 else 1002
    docker('exec', '--user', f'{untrusted}:{untrusted}', daemon.name, 'sh', '-c',
           'mv /data/ancestor/.session /data/ancestor/.original-session && '
           'mkdir -m 0700 /data/ancestor/.session')
    info = {'length': 8, 'name': 'refused', 'piece length': 16384,
            'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
    hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
    (daemon.directory / 'refused.torrent').write_bytes(encode({'info': info}))
    daemon.call('load.start', '', '/data/refused.torrent')
    daemon.wait(lambda: 'RR load initialization refused: ' + hash_ in
                (daemon.directory / 'native.log').read_text() or
                'RR migration reservation load refused: ' + hash_ in
                (daemon.directory / 'native.log').read_text() or
                'erasedata: load refused H=' + hash_ in
                (daemon.directory / 'native.log').read_text(), 'visible asynchronous refusal')
    assert daemon.call('system.pid') > 0
    assert daemon.call('d.hash', unrelated) == unrelated
    assert hash_ not in [row[0] for row in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
    assert '/data/ancestor' in (daemon.directory / 'native.log').read_text()
    docker('exec', '--user', f'{untrusted}:{untrusted}', daemon.name,
           'rmdir', '/data/ancestor/.session')
    (ancestor / '.original-session').rename(daemon.session)
    ancestor.chmod(0o755)



def blocking_hook(daemon, name):
    # A hook that holds the main thread inside its current pass until the test
    # creates <name>-go; <name>-held says it is holding.
    script = daemon.directory / (name + '.sh')
    script.write_text('touch /data/%s-held; i=0\n'
                      'while [ ! -e /data/%s-go ] && [ $i -lt 400 ]; do sleep 0.05; i=$((i+1)); done\n'
                      % (name, name))
    return 'execute.nothrow=sh,/data/' + name + '.sh'


def wait_file(daemon, name):
    daemon.wait(lambda: (daemon.directory / name).exists(), name, timeout=20)


def untrusted_uid():
    # The actor is a different Unix UID; same-UID processes remain trusted.
    return 1001 if os.getuid() != 1001 else 1002


def move_session_below_ancestor(daemon):
    daemon.stop()
    ancestor = daemon.directory / 'ancestor'
    ancestor.mkdir(mode=0o755)
    daemon.session.rename(ancestor / '.session')
    daemon.session = ancestor / '.session'
    rc = daemon.directory / 'test.rc'
    rc.write_text(rc.read_text().replace('session.path.set=/data/.session',
                                         'session.path.set=/data/ancestor/.session'))
    return ancestor


def pass_external_writer(daemon):
    # The SB-09 image gate: a scheduled command reads the stop intents of every
    # download, then holds the main thread while a writer outside the daemon
    # (same UID) records the stop counter of an erased hash, then loads that
    # hash. The load runs as main-thread callbacks after the pass of the
    # scheduled command ended, and must take the recorded generation, so the
    # torrent still runs after a restart. Readers inside one held pass are
    # TestSessionPath::test_readers_see_new_names.
    hash_ = daemon.fixture('pass-writer')
    daemon.fixture('pass-writer-unrelated')
    (daemon.directory / 'pass-reload.torrent').write_bytes((daemon.directory / 'pass-writer.torrent').read_bytes())
    daemon.call('d.stop', hash_)
    daemon.call('d.start', hash_)
    daemon.call('d.erase', hash_)
    journal = daemon.session / '.rutorrent-stop-intents' / hash_
    assert not journal.exists()
    daemon.call('method.insert', '', 'pass.writer', 'simple',
                'd.multicall2=main,d.stop_generation=;' + blocking_hook(daemon, 'writer') +
                ';load.start=/data/pass-reload.torrent')
    daemon.call('schedule', '', 'pass_writer', '0', '0', 'pass.writer=')
    wait_file(daemon, 'writer-held')
    journal.write_bytes(b'0000000000000008\n')
    journal.chmod(0o600)
    (daemon.directory / 'writer-go').touch()
    daemon.wait(lambda: daemon.call('d.hash', hash_) == hash_, 'reload after the held pass')
    daemon.call('session.save')
    saved = daemon.session / (hash_ + '.torrent.rtorrent')
    daemon.wait(lambda: b'15:stop_generation' in saved.read_bytes(), 'session save')
    data = saved.read_bytes()
    begin = data.index(b'15:stop_generationi') + 19
    assert data[begin:data.index(b'e', begin)] == b'8', 'saved stop_generation ' + data[begin:begin + 20].decode()
    daemon.stop()
    daemon.start()
    assert daemon.call('d.state', hash_) == 1


def pass_rpc_boundary(daemon):
    # An RPC request runs after the event wait of the iteration whose scheduled
    # work pinned the session directory. It must walk again: a directory that
    # another UID replaced under a writable ancestor during the wait is refused.
    ancestor = move_session_below_ancestor(daemon)
    daemon.start()
    hash_ = daemon.fixture('rpc-boundary')
    daemon.call('method.insert', '', 'pass.pin', 'simple',
                'd.multicall2=main,d.stop_generation=;' + blocking_hook(daemon, 'pin'))
    daemon.call('schedule', '', 'pass_pin', '0', '0', 'pass.pin=')
    wait_file(daemon, 'pin-held')
    ancestor.chmod(0o777)
    untrusted = untrusted_uid()
    docker('exec', '--user', f'{untrusted}:{untrusted}', daemon.name, 'sh', '-c',
           'mv /data/ancestor/.session /data/ancestor/.original-session && '
           'mkdir -m 0700 /data/ancestor/.session')
    (daemon.directory / 'pin-go').touch()
    time.sleep(.3)  # The main thread finishes the scheduled work and waits for events.
    try:
        token = daemon.call('d.stop_generation', hash_)
        raise AssertionError('RPC used the pass of the scheduled work: ' + token)
    except xmlrpc.client.Fault as fault:
        assert 'unsafe session path ancestor ownership or mode: /data/ancestor ' in fault.faultString, fault.faultString
    assert daemon.call('system.pid') > 0
    docker('exec', '--user', f'{untrusted}:{untrusted}', daemon.name, 'rmdir', '/data/ancestor/.session')
    (ancestor / '.original-session').rename(daemon.session)
    ancestor.chmod(0o755)



def pass_iteration_boundary(daemon):
    # Scheduled work of a later main-loop iteration starts a new pass: a Stop
    # run there must refuse a session directory that another UID replaced
    # under a writable ancestor after an earlier iteration attested it, not
    # record the Stop in the detached original. No RPC runs in between.
    ancestor = move_session_below_ancestor(daemon)
    daemon.start()
    hash_ = daemon.fixture('iteration-boundary')
    daemon.call('method.insert', '', 'pass.pin', 'simple',
                'd.multicall2=main,d.stop_generation=;' + blocking_hook(daemon, 'pin'))
    daemon.call('method.insert', '', 'pass.stop', 'simple', 'd.multicall2=main,d.stop=')
    daemon.call('schedule', '', 'pass_pin', '0', '0', 'pass.pin=')
    daemon.call('schedule', '', 'pass_stop', '3', '0', 'pass.stop=')
    wait_file(daemon, 'pin-held')
    ancestor.chmod(0o777)
    untrusted = untrusted_uid()
    docker('exec', '--user', f'{untrusted}:{untrusted}', daemon.name, 'sh', '-c',
           'mv /data/ancestor/.session /data/ancestor/.original-session && '
           'mkdir -m 0700 /data/ancestor/.session')
    (daemon.directory / 'pin-go').touch()
    log = daemon.directory / 'native.log'
    daemon.wait(lambda: 'Scheduled command failed: key=pass_stop' in log.read_text() or
                (ancestor / '.original-session' / '.rutorrent-stop-intents' / hash_).exists(),
                'scheduled Stop')
    assert not (ancestor / '.original-session' / '.rutorrent-stop-intents' / hash_).exists()
    assert daemon.call('d.state', hash_) == 1
    docker('exec', '--user', f'{untrusted}:{untrusted}', daemon.name, 'rmdir', '/data/ancestor/.session')
    (ancestor / '.original-session').rename(daemon.session)
    ancestor.chmod(0o755)

def session_changed_mid_load(daemon, what):
    # While the start-up load pass holds the main thread inside the first
    # loaded torrent, the session path changes as `what` names:
    #   session             root replaces the session directory with a copy
    #                       that another UID owns;
    #   ancestor            another UID swaps the session directory under an
    #                       ancestor that the daemon's UID made writable;
    #   ancestor-widened, session-widened, sidecar-widened: the daemon's UID
    #                       gives the ancestor, the session directory or
    #                       .rutorrent-stop-intents a mode that a walk refuses;
    #   ancestor-symlinked  the daemon's UID replaces the ancestor with a
    #                       symlink to its moved original (every inode stays);
    #   planted             the daemon's UID makes the session directory
    #                       writable for others, then another UID plants each
    #                       torrent's .torrent and a .torrent.rtorrent of its own.
    # Every torrent loaded after the first is refused with a walk's reason in a
    # log line that names it, the daemon and the first torrent stay, no planted
    # state is loaded, and nothing more is written into a detached original.
    ancestor = move_session_below_ancestor(daemon)
    daemon.start()
    hashes = [daemon.fixture('mid-load-%d' % index) for index in range(6)]
    planted = daemon.directory / 'planted'
    if what == 'planted':
        # Each torrent's own saved state with custom1=planted, readable by the other UID.
        planted.mkdir(mode=0o755)
        for hash_ in hashes:
            daemon.call('d.custom1.set', hash_, 'planted')
        daemon.call('session.save')
        for hash_ in hashes:
            state = daemon.session / (hash_ + '.torrent.rtorrent')
            daemon.wait(lambda: b'7:planted' in state.read_bytes(), 'planted state saved')
            for suffix in ('.torrent', '.torrent.rtorrent'):
                (planted / (hash_ + suffix)).write_bytes((daemon.session / (hash_ + suffix)).read_bytes())
                (planted / (hash_ + suffix)).chmod(0o644)
            daemon.call('d.custom1.set', hash_, '')
    if what == 'sidecar-widened':
        # A Stop creates .rutorrent-stop-intents, which the load pass then holds.
        daemon.call('d.stop', hashes[0])
        daemon.call('d.start', hashes[0])
    daemon.call('session.save')
    daemon.stop()
    if what == 'planted':
        assert not any(b'7:planted' in (daemon.session / (hash_ + '.torrent.rtorrent')).read_bytes()
                       for hash_ in hashes)
    blocking_hook(daemon, 'swap')
    (daemon.directory / 'swap-once.sh').write_text(
        '[ -e /data/swap-fired ] && exit 0\ntouch /data/swap-fired\necho "$1" > /data/swap-first\n'
        'exec sh /data/swap.sh\n')
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write('method.set_key=event.download.inserted_session,swap_once,'
                 '"execute.nothrow=sh,/data/swap-once.sh,$d.hash="\n')
    daemon.run()
    original = ancestor / '.original-session'
    untrusted = untrusted_uid()
    try:
        wait_file(daemon, 'swap-held')
        if what in ('session', 'ancestor'):
            # The replacement is a readable copy, so upstream still reads each
            # .torrent by path and only the native sidecar checks refuse.
            docker('exec', '--user', '0:0', daemon.name, 'sh', '-c',
                   'cp -a /data/ancestor/.session /data/ancestor/.replacement && '
                   'find /data/ancestor/.replacement -type d -exec chmod 0755 {} + && '
                   'find /data/ancestor/.replacement -type f -exec chmod 0644 {} +')
        if what == 'session':
            docker('exec', '--user', '0:0', daemon.name, 'sh', '-c',
                   f'chown -R {untrusted}:{untrusted} /data/ancestor/.replacement && '
                   'chmod 0777 /data/ancestor/.replacement && '
                   'mv /data/ancestor/.session /data/ancestor/.original-session && '
                   'mv /data/ancestor/.replacement /data/ancestor/.session')
            reason = 'unsafe session path component ownership or mode: /data/ancestor/.session '
        elif what == 'ancestor':
            ancestor.chmod(0o777)
            docker('exec', '--user', f'{untrusted}:{untrusted}', daemon.name, 'sh', '-c',
                   'mv /data/ancestor/.session /data/ancestor/.original-session && '
                   'mv /data/ancestor/.replacement /data/ancestor/.session')
            reason = 'unsafe session path ancestor ownership or mode: /data/ancestor '
        elif what == 'ancestor-widened':
            ancestor.chmod(0o777)
            reason = 'unsafe session path ancestor ownership or mode: /data/ancestor '
        elif what == 'session-widened':
            daemon.session.chmod(0o2777)
            reason = 'unsafe session directory ownership or mode: /data/ancestor/.session/ '
        elif what == 'sidecar-widened':
            (daemon.session / '.rutorrent-stop-intents').chmod(0o750)
            reason = ('unsafe stop intent directory ownership or mode: '
                      '/data/ancestor/.session/.rutorrent-stop-intents ')
        elif what == 'ancestor-symlinked':
            ancestor.rename(daemon.directory / 'ancestor-moved')
            os.symlink('ancestor-moved', ancestor)
            reason = 'cannot open session path component: /data/ancestor: '
        else:
            daemon.session.chmod(0o2777)
            docker('exec', '--user', f'{untrusted}:{untrusted}', daemon.name, 'sh', '-c',
                   'for f in /data/planted/*; do cp "$f" /data/ancestor/.session/.planted && '
                   'mv /data/ancestor/.session/.planted "/data/ancestor/.session/${f##*/}" || exit 1; done')
            reason = 'unsafe session directory ownership or mode: /data/ancestor/.session/ '
        def sidecars():
            return sorted((str(path.relative_to(original)), path.stat().st_size, path.stat().st_mtime_ns)
                          for name in ('.rutorrent-stop-intents', '.retrackers-migration')
                          for path in (original / name).rglob('*'))
        before = sidecars() if original.exists() else None
        (daemon.directory / 'swap-go').touch()
        daemon.wait(lambda: daemon.call('system.pid') > 0, 'SCGI readiness after the load pass')
        time.sleep(1)
        lines = (daemon.directory / 'native.log').read_text().splitlines()
        first = (daemon.directory / 'swap-first').read_text().strip()
        rows = daemon.call('d.multicall2', '', '', 'd.hash=', 'd.state=', 'd.is_open=', 'd.hashing=',
                           'd.custom1=', 'd.message=')
        for row in rows:
            print('OBS mid-load %s row %s' % (what, ' | '.join(str(v) for v in row)), flush=True)
        unseen = [hash_ for hash_ in hashes if hash_ != first and
                  not any(hash_ in line and reason in line for line in lines)]
        print('OBS mid-load %s rows=%d refused-with-reason=%d of %d' %
              (what, len(rows), len(hashes) - 1 - len(unseen), len(hashes) - 1), flush=True)
        assert first in hashes, first
        assert not unseen, 'no log line with the refusal reason for ' + ' '.join(unseen)
        assert [row[0] for row in rows] == [first], rows
        assert daemon.call('system.pid') > 0
        if before is not None:
            assert sidecars() == before
    finally:
        docker('rm', '-f', daemon.name, check=False)
        docker('run', '--rm', '--network', 'none', '--user', '0:0', '-v', str(daemon.directory) + ':/data',
               '--entrypoint', 'sh', daemon.image, '-c',
               'if [ -L /data/ancestor ]; then rm /data/ancestor && mv /data/ancestor-moved /data/ancestor; fi; '
               'if [ -d /data/ancestor/.original-session ]; then rm -rf /data/ancestor/.session && '
               'mv /data/ancestor/.original-session /data/ancestor/.session; fi; '
               'rm -rf /data/ancestor/.replacement; '
               f'chown -R {os.getuid()}:{os.getgid()} /data && chmod 0755 /data/ancestor && '
               'chmod 02700 /data/ancestor/.session && '
               'if [ -d /data/ancestor/.session/.rutorrent-stop-intents ]; then '
               'chmod 0700 /data/ancestor/.session/.rutorrent-stop-intents; fi')


def rr_same_pass(daemon, journal_missing):
    # An RR journal written and read inside one request: one system.multicall
    # runs d.retrackers.begin_original twice for the same torrent, and the second
    # call and every later status see the first call's preclaim receipt. With the
    # journal directory removed first, the readers find it missing and the
    # writer that creates it must make them look again.
    hash_ = daemon.fixture('samepass')
    if journal_missing:
        (daemon.session / '.retrackers-migration').rmdir()
    args = [hash_, daemon.call('d.local_id', hash_), '0' * 64, str(daemon.call('d.state', hash_))]
    calls = [{'methodName': 'system.retrackers.status', 'params': ['', hash_]},
             {'methodName': 'd.retrackers.begin_original', 'params': args},
             {'methodName': 'system.retrackers.status', 'params': ['', hash_]},
             {'methodName': 'd.retrackers.begin_original', 'params': args},
             {'methodName': 'system.retrackers.status', 'params': ['', hash_]}]
    results = [r[0] if isinstance(r, list) else r for r in daemon.call('system.multicall', calls)]
    assert results[0] == 'none', results
    assert results[1].startswith('v2:original:1:') and results[3] == results[1], results
    assert results[2] == results[4] == 'claimed-original', results
    assert daemon.call('system.retrackers.status', '', hash_) == 'claimed-original'
    assert (daemon.session / '.retrackers-migration' / (hash_ + '.preclaim.receipt')).exists()

def erase_guard_preflight(daemon):
    hash_ = daemon.fixture('erase-guard')
    unrelated = daemon.fixture('erase-unrelated')
    daemon.call('method.set_key', '', 'event.download.erased', 'review-path-change',
                'execute.nothrow=chmod,0755,/data/.session/.retrackers-migration')
    try:
        daemon.call('d.erase', hash_)
        assert hash_ not in [row[0] for row in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
        try:
            daemon.call('d.hash', hash_)
            raise AssertionError('erased torrent still responds outside main view')
        except xmlrpc.client.Fault as error:
            assert 'info-hash not found' in error.faultString
        assert daemon.call('d.hash', unrelated) == unrelated
    finally:
        (daemon.session / '.retrackers-migration').chmod(0o700)
        daemon.call('method.set_key', '', 'event.download.erased', 'review-path-change')


def owner_cut(daemon):
    hash_ = daemon.fixture('owner-cut')
    daemon.call('d.custom.set', hash_, 'cut-witness', 'kept')
    tx, incarnation = daemon.begin(hash_)
    try:
        daemon.call('d.retrackers.finish_original', hash_, tx, incarnation)
    except (OSError, RuntimeError):
        pass
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                'destructive test cut')
    assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '137'
    docker('rm', daemon.name)
    daemon.cut = ''
    daemon.start()
    assert daemon.call('d.state', hash_) == 1
    assert daemon.call('d.custom', hash_, 'cut-witness') == 'kept'
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == ''
    assert daemon.call('system.retrackers.status', '', hash_) == 'finalized'
    pointer = daemon.session / '.retrackers-migration' / (hash_ + '.owner.current')
    assert pointer.read_text().startswith('ordinary:')
    daemon.call('d.erase', hash_)
    assert not daemon.call('d.multicall2', '', 'main', 'd.hash=')


def owner_cut_retry(daemon):
    hash_ = daemon.fixture('owner-cut-retry')
    tx, incarnation = daemon.begin(hash_)
    try:
        daemon.call('d.retrackers.finish_original', hash_, tx, incarnation)
        raise AssertionError('test-cut build did not throw')
    except xmlrpc.client.Fault as error:
        assert 'RR test owner ordinary publication failure.' in error.faultString
    pointer = daemon.session / '.retrackers-migration' / (hash_ + '.owner.current')
    assert pointer.read_text().startswith('active:')
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    assert pointer.read_text().startswith('ordinary:')
    assert daemon.call('d.state', hash_) == 1
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == ''
    daemon.call('d.erase', hash_)
    assert not daemon.call('d.multicall2', '', 'main', 'd.hash=')


def enqueue(daemon, hash_):
    local = daemon.call('d.local_id', hash_)
    marker = daemon.call('d.retrackers.enqueue_original', hash_, local, '0' * 64,
                         str(daemon.call('d.state', hash_)))
    queue = daemon.call('d.custom', hash_, 'retrackers-queued')
    return local, marker, marker.rsplit(':', 1)[1], daemon.call('d.incarnation', hash_), queue[68:]


def expect_fault(operation, detail):
    try:
        operation()
    except xmlrpc.client.Fault as error:
        assert detail in error.faultString, error.faultString
    else:
        raise AssertionError('Expected refusal: ' + detail)


def rename_fallback(daemon):
    hash_ = daemon.fixture('rename-claim')
    token = daemon.call('d.stop_close_claim', hash_, 'b' * 32)
    assert token and daemon.call('d.state', hash_) == 0
    receipt = daemon.session / '.rutorrent-stop-intents' / (hash_ + '.claim')
    assert receipt.stat().st_nlink == 1
    unrelated = daemon.fixture('rename-unrelated')
    hash_ = daemon.fixture('rename-capsule')
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    daemon.call('d.retrackers.capture_erase', hash_, local, marker, hash_, tx, '0' * 64)
    assert hash_ not in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
    journal = daemon.session / '.retrackers-migration'
    for suffix in ('.rollback.torrent', '.rollback.torrent.rtorrent',
                   '.rollback.torrent.libtorrent_resume', '.benc', '.backup.benc', '.target'):
        assert (journal / (hash_ + suffix)).stat().st_nlink == 1
    assert daemon.call('d.hash', unrelated) == unrelated
    assert daemon.session.stat().st_mode & 0o7777 == 0o2700
    # Seven publications above; the classified fallback report appears once.
    reports = [line for line in (daemon.directory / 'native.log').read_text().splitlines()
               if 'checked rename fallback' in line]
    fallback = bool(daemon.cut) or bool(SETTINGS['seccomp'])
    assert len(reports) == (1 if fallback else 0), reports
    if fallback:
        assert reports[0].endswith('reported once per process'), reports


def uncaptured_remove(daemon):
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    hash_ = daemon.fixture('remove-uncaptured', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    assert 'wp:' + local in daemon.call('method.list_keys', '', 'rr.receipts.v1')
    daemon.call('d.erase', hash_)
    assert hash_ not in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
    assert 'wp:' + local not in daemon.call('method.list_keys', '', 'rr.receipts.v1')
    assert not (daemon.session / (hash_ + '.torrent')).exists()
    daemon.stop()
    daemon.start()
    assert hash_ not in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')]


def retry_cancel(daemon):
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    hash_ = daemon.fixture('retry-cancel', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    first = f'r1:{queue}:1:{int(time.time()) + 60}:capture-refused'
    cancel = lambda expected, new: daemon.call('d.retrackers.defer_original', hash_, tx, incarnation,
                                              queue, expected, new)
    expect_fault(lambda: cancel('stale', first), 'retry state')
    expect_fault(lambda: cancel('', first.replace('capture-refused', 'untrusted-text')), 'retry state')
    expect_fault(lambda: cancel('', first.replace(':1:', ':2:')), 'advance once')
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == ''
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == marker
    assert cancel('', first) == 'cancelled'
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == first
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == ''
    assert daemon.call('d.custom', hash_, 'retrackers-queued').endswith(queue)
    assert daemon.call('d.custom', hash_, 'retrackers-queue-finished') == ''
    assert 'wp:' + local not in daemon.call('method.list_keys', '', 'rr.receipts.v1')
    daemon.stop(kill=True)
    daemon.start()
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == first
    assert daemon.call('d.custom', hash_, 'retrackers-queued').endswith(queue)
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    previous = first
    for count in range(2, 7):
        local, marker, tx, incarnation, same_queue = enqueue(daemon, hash_)
        assert same_queue == queue
        assert 'wp:' + local in daemon.call('method.list_keys', '', 'rr.receipts.v1')
        due = 0 if count == 6 else int(time.time()) + 60
        retry = f'r1:{queue}:{count}:{due}:source-not-ready'
        assert cancel(previous, retry) == 'cancelled'
        previous = retry
    assert 'retries exhausted' in daemon.call('d.message', hash_)
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == previous
    # The daemon's own volatile status must follow durable retry/Q changes too.
    daemon.call('d.custom.set', hash_, 'retrackers-retry', '')
    assert daemon.call('d.message', hash_) == '', 'cleared retry retained stale owned exhaustion status'
    daemon.call('d.custom.set', hash_, 'retrackers-retry', previous)
    old_queue = daemon.call('d.custom', hash_, 'retrackers-queued')
    daemon.call('d.custom.set', hash_, 'retrackers-queued', old_queue[:68] + 'f' * 32)
    assert daemon.call('d.message', hash_) == '', 'volatile exhaustion escaped its exact queue generation'
    daemon.call('d.custom.set', hash_, 'retrackers-queued', old_queue)
    daemon.call('d.message.set', hash_, '')
    assert 'retries exhausted' in daemon.call('d.message', hash_), 'terminal status lost when tracker clears message'
    daemon.call('d.message.set', hash_, 'independent operator message')
    assert daemon.call('d.message', hash_) == 'independent operator message'
    daemon.call('d.message.set', hash_, '')
    daemon.stop(kill=True)
    daemon.start()
    assert 'retries exhausted' in daemon.call('d.message', hash_), 'durable terminal status lost after restart'
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == previous
    old_queue = daemon.call('d.custom', hash_, 'retrackers-queued')
    daemon.call('d.custom.set', hash_, 'retrackers-queued', old_queue[:68] + 'f' * 32)
    assert daemon.call('d.message', hash_) == '', 'terminal status escaped its exact queue generation'
    daemon.call('d.custom.set', hash_, 'retrackers-queued', old_queue)
    daemon.call('d.erase', hash_)


def retry_wait(daemon):
    # Temporary unreadiness is a wait: a wait reason may keep the attempt count
    # with a future due. Counted reasons, the +1 step of applications without
    # waits, and the terminal sixth attempt keep their rules.
    assert daemon.call('system.retrackers.retry_waits', '') == 1
    assert 'system.retrackers.retry_waits' in daemon.call('system.listMethods')
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    hash_ = daemon.fixture('retry-wait', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    later = lambda seconds=60: int(time.time()) + seconds

    def defer(expected, new):
        return daemon.call('d.retrackers.defer_original', hash_, tx, incarnation, queue, expected, new)

    previous = f'r1:{queue}:1:{later()}:transport-unavailable'
    assert defer('', previous) == 'cancelled'
    for reason in ('source-not-ready', 'transport-unavailable'):
        local, marker, tx, incarnation, _ = enqueue(daemon, hash_)
        wait = f'r1:{queue}:1:{later(90)}:{reason}'
        assert defer(previous, wait) == 'cancelled', 'wait refused: ' + reason
        assert daemon.call('d.custom', hash_, 'retrackers-retry') == wait
        previous = wait
    local, marker, tx, incarnation, _ = enqueue(daemon, hash_)
    for reason in ('capture-refused', 'preflight-refused'):
        expect_fault(lambda: defer(previous, f'r1:{queue}:1:{later(120)}:{reason}'), 'advance once or wait')
    expect_fault(lambda: defer(previous, f'r1:{queue}:1:0:source-not-ready'), 'retry state')
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == previous
    for count in range(2, 7):
        if count > 2:
            local, marker, tx, incarnation, _ = enqueue(daemon, hash_)
        new = f'r1:{queue}:{count}:{0 if count == 6 else later()}:capture-refused'
        assert defer(previous, new) == 'cancelled', 'counted step refused at ' + str(count)
        previous = new
    assert 'retries exhausted' in daemon.call('d.message', hash_)
    local, marker, tx, incarnation, _ = enqueue(daemon, hash_)
    expect_fault(lambda: defer(previous, f'r1:{queue}:6:{later()}:source-not-ready'), 'retry state')
    expect_fault(lambda: defer(previous, f'r1:{queue}:5:{later()}:source-not-ready'), 'advance once or wait')
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == previous


def retry_new_queue(daemon):
    hash_ = daemon.fixture('retry-new-queue', start=False)
    stale = 'r1:' + 'f' * 32 + ':6:0:source-not-ready'
    daemon.call('d.custom.set', hash_, 'retrackers-retry', stale)
    daemon.call('d.message.set', hash_,
                'retrackers: retries exhausted; inspect d.custom=retrackers-retry; queued work retained')
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == ''
    assert daemon.call('d.message', hash_) == ''
    assert daemon.call('d.retrackers.cancel_original', hash_, tx, incarnation, queue) == 'cancelled'
    daemon.call('d.erase', hash_)
    hash_ = daemon.fixture('retry-new-queue-message', start=False)
    daemon.call('d.custom.set', hash_, 'retrackers-retry', stale)
    daemon.call('d.message.set', hash_, 'independent operator message')
    enqueue(daemon, hash_)
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == ''
    assert daemon.call('d.message', hash_) == 'independent operator message'


def captured_remove(daemon):
    hash_ = daemon.fixture('captured-remove')
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    expect_fault(lambda: daemon.call('d.retrackers.capture_erase', hash_, local, marker, hash_,
                                    tx, '0' * 64), 'captured intent held')
    retry = f'r1:{queue}:1:{int(time.time()) + 60}:capture-refused'
    # cancel_original keeps exactly three arguments; a retry CAS is defer_original.
    expect_fault(lambda: daemon.call('d.retrackers.cancel_original', hash_, tx, incarnation,
                                    queue, '', retry), 'needs exact transaction')
    expect_fault(lambda: daemon.call('d.retrackers.defer_original', hash_, tx, incarnation,
                                    queue), 'defer needs')
    expect_fault(lambda: daemon.call('d.retrackers.defer_original', hash_, tx, incarnation,
                                    queue, '', retry), 'RR original defer is blocked by capture')
    expect_fault(lambda: daemon.call('d.retrackers.cancel_original', hash_, tx, incarnation,
                                    queue), 'RR original cancel is blocked by capture')
    expect_fault(lambda: daemon.call('d.erase', hash_),
                 'RR original claim blocks direct erase: RR original cancel is blocked by capture')
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == ''
    assert daemon.call('d.hash', hash_) == hash_
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == marker
    daemon.call('session.save')


def partial_capture_remove(daemon):
    hash_ = daemon.fixture('partial-capture-remove')
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    journal = daemon.session / '.retrackers-migration'
    partial = journal / (hash_ + '.rollback.torrent')
    partial.write_bytes(b'partial captured snapshot')
    partial.chmod(0o600)
    # The dispatcher status agrees with every guard: partial publication is held.
    status = daemon.call('system.retrackers.original_claim', '', hash_)
    assert status == 'held', 'partial publication reported as ' + status[:9]
    before = sorted(x.name for x in journal.iterdir())
    expect_fault(lambda: daemon.call('d.retrackers.capture_erase', hash_, local, marker, hash_,
                                    tx, '0' * 64), 'blocked by an existing capture')
    assert sorted(x.name for x in journal.iterdir()) == before, 'refused capture changed the journal'
    retry = f'r1:{queue}:1:{int(time.time()) + 60}:capture-refused'
    expect_fault(lambda: daemon.call('d.retrackers.defer_original', hash_, tx, incarnation,
                                    queue, '', retry), 'blocked by capture')
    expect_fault(lambda: daemon.call('d.retrackers.finish_original', hash_, tx, incarnation),
                 'blocked by capture')
    expect_fault(lambda: daemon.call('d.erase', hash_),
                 'RR original claim blocks direct erase: RR original cancel is blocked by capture')
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == ''
    assert partial.read_bytes() == b'partial captured snapshot'
    assert daemon.call('d.hash', hash_) == hash_
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == marker
    # A capsule part without any claim refuses a new queued claim too.
    other = daemon.fixture('partial-capture-enqueue')
    orphan = journal / (other + '.backup.benc')
    orphan.write_bytes(b'orphan capsule part')
    orphan.chmod(0o600)
    expect_fault(lambda: enqueue(daemon, other), 'prior authority must be retired')
    assert daemon.call('d.custom', other, 'retrackers-queued') == ''
    assert daemon.call('system.retrackers.original_claim', '', other) == 'none'
    # Unknown capture stays held; only migration recovery can resolve it.


def capture_existing_capsule(daemon):
    # Same-hash capsule names that already exist are refused before any side
    # effect: an existing file and a dangling symlink stay byte-for-byte.
    journal = daemon.session / '.retrackers-migration'
    for kind, suffix in (('file', '.backup.benc'), ('symlink', '.target')):
        hash_ = daemon.fixture('capture-existing-' + kind)
        local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
        victim = journal / (hash_ + suffix)
        if kind == 'file':
            victim.write_bytes(b'retain-me')
            victim.chmod(0o600)
        else:
            os.symlink('missing-target', victim)
        before = sorted(x.name for x in journal.iterdir())
        expect_fault(lambda: daemon.call('d.retrackers.capture_erase', hash_, local, marker, hash_,
                                        tx, '0' * 64), 'blocked by an existing capture')
        if kind == 'file':
            assert victim.read_bytes() == b'retain-me', 'existing capsule file overwritten'
        else:
            assert victim.is_symlink() and os.readlink(victim) == 'missing-target'
        assert sorted(x.name for x in journal.iterdir()) == before, 'refused capture changed the journal'
        assert daemon.call('d.hash', hash_) == hash_
        assert daemon.call('system.retrackers.original_claim', '', hash_) == 'held'


def defer_crash(daemon):
    hash_ = daemon.fixture('defer-crash', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    retry = f'r1:{queue}:1:{int(time.time()) + 60}:capture-refused'
    try:
        daemon.call('d.retrackers.defer_original', hash_, tx, incarnation, queue, '', retry)
        raise AssertionError('defer crash cut was not reached')
    except (OSError, RuntimeError):
        pass
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                'durable deferred cancellation crash')
    assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '137'
    docker('rm', daemon.name)
    daemon.cut = ''
    daemon.start()
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == retry
    assert daemon.call('d.custom', hash_, 'retrackers-queued').endswith(queue)
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == ''
    assert daemon.call('d.custom', hash_, 'retrackers-recovery-ack') == ''
    assert daemon.call('d.custom', hash_, 'retrackers-queue-finished') == ''
    daemon.call('d.erase', hash_)


def shutdown_early_save(daemon, hook=False):
    witness = {}
    for index in range(29):
        hash_ = daemon.fixture('shutdown-save-' + str(index), start=False)
        witness[hash_] = 'latest-label-' + str(index)
    # Initial full saves must finish before the latest edits, which get no
    # explicit save command and must survive solely through shutdown handling.
    daemon.call('session.save')
    daemon.wait(lambda: all((daemon.session / (h + '.torrent.rtorrent')).exists() for h in witness),
                'initial save triples')
    if hook:
        # The docker-rutorrent rc hook, kept for 0.9.8 and unpatched daemons.
        daemon.call('method.set_key', '', 'event.system.shutdown', 'docker_rutorrent_early_save', 'session.save=')
    for hash_, value in witness.items():
        daemon.call('d.custom1.set', hash_, value)
    docker('kill', '--signal', 'SIGINT', daemon.name)
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                'early save destructive cut')
    assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '137'
    docker('rm', daemon.name)
    daemon.cut = ''
    daemon.start()
    for hash_, value in witness.items():
        assert daemon.call('d.custom1', hash_) == value, hash_
    assert daemon.session.stat().st_mode & 0o7777 == 0o2700
    print('  latest shutdown labels restored: 29/29', flush=True)


def dispatcher_gate(daemon):
    # The 1 s dispatcher schedule launches dispatch.php only when a queue of
    # its user has work (rr_dispatch_need in src/command_download.cc).
    compile_fixture(daemon, 'fake-php.cc', 'fake-php')
    scripts = daemon.directory / 'app' / 'plugins' / 'retrackers'
    scripts.mkdir(parents=True)
    for path in (daemon.directory, daemon.directory / 'app', scripts.parent, scripts):
        path.chmod(0o755)
    for script in ('dispatch.php', 'update.php'):
        (scripts / script).write_text('<?php\n')
        (scripts / script).chmod(0o644)
    (daemon.directory / 'fake-php').chmod(0o755)
    daemon.stop()
    daemon.environment = {'RUTORRENT_NATIVE_PHP': '/data/fake-php', 'RUTORRENT_NATIVE_APP_ROOT': '/data/app'}
    daemon.start()
    user = 'gateuser'
    digest = hashlib.sha256(user.encode()).hexdigest()
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    daemon.call('method.set_key', '', 'rr.receipts.v1', 'pv:' + 'a' * 32, '1')
    daemon.call('method.set_key', '', 'rr.receipts.v1', 'pf:' + digest + ':' + 'b' * 64, '1')
    actors = daemon.directory / 'actor.log'
    passes = lambda: [line for line in (actors.read_text().splitlines() if actors.exists() else [])
                      if '/dispatch.php ' in line]
    dispatch = lambda: daemon.call('system.retrackers.dispatcher_start', '', user)

    def settle():
        # The previous pass exits at once; the next launch reaps it first.
        time.sleep(.5)

    # Idle: the PHP-armed 1 s schedule spawns nothing.
    key = 'rr.queue.' + digest
    daemon.call('schedule.if_absent', '', key, '1', '1', 'system.retrackers.dispatcher_start=' + user)
    time.sleep(5)
    assert passes() == [], 'idle ticks spawned dispatch.php: ' + repr(passes())
    # A new queued job is dispatched within one tick.
    hash_ = daemon.fixture('gate-job', start=False)
    local = daemon.call('d.local_id', hash_)
    marker = daemon.call('d.retrackers.enqueue_original', hash_, local, digest, '0')
    tx, incarnation = marker.rsplit(':', 1)[1], daemon.call('d.incarnation', hash_)
    queue = daemon.call('d.custom', hash_, 'retrackers-queued')[68:]
    daemon.wait(lambda: passes(), 'dispatch within one tick', timeout=3)
    daemon.call('schedule.remove', '', key)
    time.sleep(1.5)
    # A live worker owns its original claim.
    assert daemon.call('system.retrackers.worker_start', '', hash_, tx, incarnation, user) == 'spawned'
    settle()
    assert dispatch() == 'idle', 'pass launched for a job with a live worker'
    # A wait with a future due needs no pass until the due time.
    due = int(time.time()) + 4
    assert daemon.call('d.retrackers.defer_original', hash_, tx, incarnation, queue, '',
                       f'r1:{queue}:1:{due}:source-not-ready') == 'cancelled'
    assert dispatch() == 'idle', 'pass launched before the wait was due'
    while time.time() <= due:
        time.sleep(.2)
    assert dispatch() == 'spawned', 'due wait was not dispatched'
    settle()
    # A terminal retry needs no pass.
    daemon.call('d.custom.set', hash_, 'retrackers-retry', f'r1:{queue}:6:0:capture-refused')
    assert dispatch() == 'idle', 'pass launched for a terminal retry'
    # A finalized claim needs a pass to dequeue; afterwards nothing is left.
    local = daemon.call('d.local_id', hash_)
    marker = daemon.call('d.retrackers.enqueue_original', hash_, local, digest, '0')
    tx, incarnation = marker.rsplit(':', 1)[1], daemon.call('d.incarnation', hash_)
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    assert dispatch() == 'spawned', 'finalized claim was not dispatched'
    settle()
    assert daemon.call('d.retrackers.dequeue_original', hash_, tx, incarnation, queue) == 'dequeued'
    assert dispatch() == 'idle'
    # Anomalies need a visible pass, at most one a minute.
    other = daemon.fixture('gate-anomaly', start=False)
    daemon.call('d.custom.set', other, 'retrackers-queued', 'q1:malformed')
    assert dispatch() == 'spawned', 'anomaly was not dispatched'
    settle()
    assert dispatch() == 'idle', 'anomaly dispatched twice within a minute'
    print('  dispatch passes: ' + str(len(passes())), flush=True)


def defer_late_failure(daemon):
    # A storage failure in the final cleanup comes after the durable release
    # and finalization, which prunes the release receipt: the published retry
    # stays, so neither the step nor a terminal exhaustion is lost.
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    journal = daemon.session / '.retrackers-migration'
    kept = []
    for index in range(8):
        hash_ = daemon.fixture('late-failure-' + str(index), start=False)
        local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
        prior = f'r1:{queue}:5:{int(time.time()) + 60}:capture-refused'
        terminal = f'r1:{queue}:6:0:capture-refused'
        daemon.call('d.custom.set', hash_, 'retrackers-retry', prior)
        # A directory under the hash's prefix fails the cleanup's unlink.
        plant = journal / (hash_ + '.unremovable')
        plant.mkdir(mode=0o700)
        expect_fault(lambda: daemon.call('d.retrackers.defer_original', hash_, tx, incarnation, queue,
                                        prior, terminal), 'final cleanup removal failed')
        finalized = journal / (hash_ + '.finalized.receipt')
        assert finalized.exists() and finalized.read_text().split(':')[2] == tx, 'release did not finalize'
        retry = daemon.call('d.custom', hash_, 'retrackers-retry')
        assert retry == terminal, f'try {index}: the finalized step was rolled back to {retry[36:]}'
        assert 'retries exhausted' in daemon.call('d.message', hash_)
        plant.rmdir()
        kept.append((hash_, terminal))
    daemon.call('session.save')
    time.sleep(1)
    daemon.stop()
    daemon.start()
    for hash_, terminal in kept:
        assert daemon.call('d.custom', hash_, 'retrackers-retry') == terminal
        assert 'retries exhausted' in daemon.call('d.message', hash_)


def defer_late_failure_cut(daemon):
    # The same rule with the failure placed deterministically after the
    # release receipt was pruned.
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    hash_ = daemon.fixture('late-failure-cut', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    journal = daemon.session / '.retrackers-migration'
    prior = f'r1:{queue}:5:{int(time.time()) + 60}:capture-refused'
    terminal = f'r1:{queue}:6:0:capture-refused'
    daemon.call('d.custom.set', hash_, 'retrackers-retry', prior)
    expect_fault(lambda: daemon.call('d.retrackers.defer_original', hash_, tx, incarnation, queue,
                                    prior, terminal), 'final cleanup failure after prune')
    assert not (journal / (hash_ + '.released.receipt')).exists()
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == terminal, 'finalized step rolled back'
    assert 'retries exhausted' in daemon.call('d.message', hash_)
    assert daemon.call('system.retrackers.original_claim', '', hash_) == 'none'
    daemon.call('session.save')
    time.sleep(1)
    daemon.stop()
    daemon.cut = ''
    daemon.start()
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == terminal
    assert 'retries exhausted' in daemon.call('d.message', hash_)


def erase_storage_refusal(daemon):
    # A storage failure while erase cancels a queued claim refuses the erase
    # with its context and keeps the download, its claim and marker.
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    hash_ = daemon.fixture('erase-storage', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    journal = daemon.session / '.retrackers-migration'
    prefix = hash_ + '.claim.' + tx
    receipt = journal / (prefix + '.late.receipt')
    sequence = int(receipt.read_text().split(':')[4]) + 1 if receipt.exists() else 1
    blocker = journal / (prefix + '.late.' + str(sequence) + '.a.torrent')
    blocker.mkdir(mode=0o700)
    expect_fault(lambda: daemon.call('d.erase', hash_),
                 'RR original claim blocks direct erase: failed to rename torrent file')
    assert daemon.call('d.hash', hash_) == hash_
    assert daemon.call('system.retrackers.original_claim', '', hash_).startswith('original:' + tx + ':')
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == marker
    blocker.rmdir()
    daemon.call('d.erase', hash_)
    assert hash_ not in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')]


def enqueue_storage_check(daemon, hash_, digest, restore):
    # The insert hook's enqueue was refused: the daemon lives, Q and the claim
    # were not left behind, and the refusal is visible and classified. Once
    # storage is back, a later enqueue of the same torrent succeeds.
    assert daemon.call('system.pid') > 0
    assert daemon.call('d.custom', hash_, 'retrackers-queued') == '', 'Q kept without a durable save'
    assert daemon.call('system.retrackers.original_claim', '', hash_) == 'none'
    assert 'session-storage-failed' in daemon.call('d.message', hash_), daemon.call('d.message', hash_)
    log = (daemon.directory / 'native.log').read_text()
    assert 'RR enqueue refused: session-storage-failed: ' + hash_ in log, log[-2000:]
    daemon.call('d.message.set', hash_, '')  # Tracker success clears the volatile message.
    assert 'session-storage-failed' in daemon.call('d.message', hash_)
    assert daemon.call('d.custom', hash_, 'retrackers-enqueue-user') == digest
    restore()
    marker = daemon.call('d.retrackers.enqueue_original', hash_, daemon.call('d.local_id', hash_), digest,
                         str(daemon.call('d.state', hash_)))
    assert marker.startswith('v2:original:'), marker
    assert daemon.call('d.custom', hash_, 'retrackers-queued').startswith('q1:' + digest + ':')
    assert daemon.call('d.custom', hash_, 'retrackers-enqueue-refusal') == ''


def enqueue_hook(daemon, digest):
    # The retrackers insert hook's native call inside cat=, as plugins/retrackers
    # installs it (retrackersNativeEnqueueExpression).
    daemon.call('method.set_key', '', 'event.download.inserted_new', 'rr_enqueue_test',
                'cat="$d.retrackers.enqueue_original={$d.local_id=,' + digest + ',$cat=$d.state=}"')


def enqueue_storage_refusal(daemon):
    # A public torrent added while the session directory refuses writes
    # (EACCES): the hook's durable Q save fails, which once ended the daemon.
    digest = 'c' * 64
    other = daemon.fixture('storage-other')
    enqueue_hook(daemon, digest)
    daemon.session.chmod(0o2500)
    try:
        hash_ = daemon.fixture('storage-eacces')
        assert daemon.call('d.hash', other) == other
        enqueue_storage_check(daemon, hash_, digest, lambda: daemon.session.chmod(0o2700))
    finally:
        daemon.session.chmod(0o2700)  # Scratch cleanup needs a writable directory.


def enqueue_storage_full(daemon):
    # The same with a full session file system (ENOSPC): a small tmpfs.
    daemon.stop()
    daemon.options = ['--tmpfs', f'/data/.session:rw,size=2m,mode=2700,uid={os.getuid()},gid={os.getgid()}']
    daemon.start()
    digest = 'd' * 64
    other = daemon.fixture('full-other')
    enqueue_hook(daemon, digest)
    docker('exec', daemon.name, 'sh', '-c', 'cat /dev/zero > /data/.session/fill; true')
    hash_ = daemon.fixture('storage-enospc')
    assert daemon.call('d.hash', other) == other
    enqueue_storage_check(daemon, hash_, digest,
                          lambda: docker('exec', daemon.name, 'rm', '/data/.session/fill'))


def late_save_schedule(daemon):
    # A failed migration late save inside an asynchronous save is reported and
    # skipped: a scheduled session.save neither ends the daemon nor stops
    # saving the downloads after the failing one.
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    hash_ = daemon.fixture('late-save-claimed', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    other = daemon.fixture('late-save-other', start=False)
    journal = daemon.session / '.retrackers-migration'
    prefix = hash_ + '.claim.' + tx
    receipt = journal / (prefix + '.late.receipt')
    sequence = int(receipt.read_text().split(':')[4]) + 1 if receipt.exists() else 1
    blocker = journal / (prefix + '.late.' + str(sequence) + '.a.torrent')
    blocker.mkdir(mode=0o700)
    daemon.call('d.custom.set', other, 'late-probe', 'saved-after-failure')
    daemon.call('schedule', '', 'rr_late_save_test', '1', '0', 'session.save=')
    sidecar = daemon.session / (other + '.torrent.rtorrent')
    daemon.wait(lambda: sidecar.exists() and b'saved-after-failure' in sidecar.read_bytes(),
                'the download after the failing one saved', timeout=15)
    assert daemon.call('system.pid') > 0
    log = (daemon.directory / 'native.log').read_text()
    assert 'RR late save ' + hash_ + ': ' in log, log[-2000:]
    blocker.rmdir()


def fixture_info(name, multi=False):
    # The info dictionary Daemon.fixture() loads under this name; a multi-file
    # one keeps the same eight bytes in NAME/a under the root NAME.
    info = {'name': name, 'piece length': 16384, 'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
    return dict(info, files=[{'length': 8, 'path': ['a']}]) if multi else dict(info, length=8)


def same_hash_job(daemon, name, paused=False, worker=True, user='txuser', prior=False, crash=False, multi=False,
                  carried=False):
    # A queued same-hash job as the retrackers plugin starts it, optionally
    # with a live native-owned worker (the fake php85 sleeping in update.php),
    # after an earlier completed job of the same torrent (prior), or with a
    # test cut ending the daemon inside the capture (crash). A carried candidate
    # brings its own resume progress, which its plain load drops.
    digest = dispatcher_actor(daemon, user) if worker else '0' * 64
    payload = daemon.directory / 'dl' / name / 'a' if multi else daemon.directory / 'dl' / name
    payload.parent.mkdir(exist_ok=True)
    payload.write_bytes(b'xxxxxxxx')  # Complete data: a seeding original.
    hash_ = daemon.fixture(name, multi=multi)
    daemon.wait(lambda: daemon.call('d.complete', hash_) == 1 and daemon.call('d.is_hash_checked', hash_) == 1,
                'source hash check complete')
    if paused:
        daemon.call('d.stop', hash_)
    assert [daemon.call(m, hash_) for m in ('d.state', 'd.is_open', 'd.is_active')] == (
        [0, 1, 0] if paused else [1, 1, 1])
    daemon.call('d.custom1.set', hash_, 'label-' + name)
    if prior:
        # A finished no-change job leaves an ordinary owner pointer behind.
        local = daemon.call('d.local_id', hash_)
        marker = daemon.call('d.retrackers.enqueue_original', hash_, local, digest,
                             str(daemon.call('d.state', hash_)))
        first, incarnation = marker.rsplit(':', 1)[1], daemon.call('d.incarnation', hash_)
        assert daemon.call('d.retrackers.finish_original', hash_, first, incarnation) == 'finalized'
        queue = daemon.call('d.custom', hash_, 'retrackers-queued')[68:]
        assert daemon.call('d.retrackers.dequeue_original', hash_, first, incarnation, queue) == 'dequeued'
        pointer = daemon.session / '.retrackers-migration' / (hash_ + '.owner.current')
        assert pointer.read_text().startswith('ordinary:'), pointer.read_text()
    local = daemon.call('d.local_id', hash_)
    marker = daemon.call('d.retrackers.enqueue_original', hash_, local, digest,
                         str(daemon.call('d.state', hash_)))
    tx, incarnation = marker.rsplit(':', 1)[1], daemon.call('d.incarnation', hash_)
    queue = daemon.call('d.custom', hash_, 'retrackers-queued')
    directory = daemon.call('d.directory_base', hash_)
    pid = None
    if worker:
        assert daemon.call('system.retrackers.worker_start', '', hash_, tx, incarnation, user) == 'spawned'
        pid = worker_pid(daemon, marker)
    # The candidate differs only outside the info dictionary, as a retracker
    # insertion does; capture binds its exact bytes.
    raw = encode({'announce': 'http://retracker.invalid/announce', 'info': fixture_info(name, multi),
                  **({'libtorrent_resume': {'bitfield': 0}} if carried else {})})
    (daemon.directory / ('candidate-' + name + '.torrent')).write_bytes(raw)
    capture = lambda: daemon.call('d.retrackers.capture_erase', hash_, local, marker, hash_, tx,
                                  hashlib.sha256(raw).hexdigest())
    if crash:
        try:
            capture()
        except (OSError, RuntimeError):
            pass
        else:
            raise AssertionError('the capture cut did not end the daemon')
    else:
        capture()
        assert hash_ not in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
    return {'hash': hash_, 'local': local, 'tx': tx, 'incarnation': incarnation, 'pid': pid,
            'name': name, 'paused': paused, 'queue': queue, 'directory': directory, 'payload': payload}


def worker_pid(daemon, marker):
    # The fake worker's pid from its actor.log line; its argv carries the marker.
    actors = daemon.directory / 'actor.log'
    def find():
        for line in actors.read_text().splitlines() if actors.exists() else []:
            if '/update.php ' in line and ' ' + marker + ' ' in line:
                return re.search(r' pid=(\d+)$', line).group(1)
    daemon.wait(find, 'worker launch')
    return find()


def same_hash_again(daemon, job, user):
    # The dispatcher's next pass for the same Q: a new claim, worker and capture.
    hash_ = job['hash']
    local = daemon.call('d.local_id', hash_)
    marker = daemon.call('d.retrackers.enqueue_original', hash_, local, hashlib.sha256(user.encode()).hexdigest(),
                         str(daemon.call('d.state', hash_)))
    tx, incarnation = marker.rsplit(':', 1)[1], daemon.call('d.incarnation', hash_)
    assert daemon.call('system.retrackers.worker_start', '', hash_, tx, incarnation, user) == 'spawned'
    pid = worker_pid(daemon, marker)
    raw = (daemon.directory / ('candidate-' + job['name'] + '.torrent')).read_bytes()
    daemon.call('d.retrackers.capture_erase', hash_, local, marker, hash_, tx, hashlib.sha256(raw).hexdigest())
    return dict(job, local=local, tx=tx, incarnation=incarnation, pid=pid)


def load_candidate(daemon, job, root=None):
    # The worker's candidate load (its J11 form, d.directory_base.set):
    # stopped, at ROOT (the source's root unless given) when apply compares it
    # with the captured one, then at the source's root as the worker's scalar
    # commands set it, carrying the source's custom values (its Q among them),
    # applied and marked ready inside its creation scope, the only place a
    # same-hash candidate's markers change.
    hash_, tx = job['hash'], job['tx']
    daemon.call('load.normal', '', '/data/candidate-' + job['name'] + '.torrent',
                'd.directory_base.set=' + (root or job['directory']),
                'd.custom.set=retrackers-recovery,v2:candidate-claim:' + tx,
                'd.custom.set=retrackers-queued,' + job['queue'],
                'd.custom1.set=label-' + job['name'],
                'd.retrackers.apply=' + hash_ + ',' + job['local'] + ',' + tx,
                'd.directory_base.set=' + job['directory'],
                'd.custom.set=retrackers-recovery,v2:candidate-ready:' + tx,
                'd.custom.set=retrackers-recovery-ack,v2:candidate-ready:' + tx)
    daemon.wait(lambda: daemon.call('d.hash', hash_) == hash_, 'candidate load')
    assert daemon.call('d.custom', hash_, 'retrackers-recovery-ack') == 'v2:candidate-ready:' + tx
    return daemon.call('d.incarnation', hash_)


def kill_worker(daemon, job):
    docker('exec', daemon.name, 'sh', '-c', 'kill -9 ' + job['pid'])


def owner_restored(daemon, job, completed, counted=0):
    # The original's run and open state and its label; its claim retired with
    # Q completed (commit: dequeue next) or owed (rollback: enqueue again).
    # A worker-exit rollback spends one counted attempt (capture-refused, due
    # 2^count seconds later); a commit or a startup restoration spends none.
    hash_ = job['hash']
    retry = daemon.call('d.custom', hash_, 'retrackers-retry')
    if counted:
        fields = retry.split(':')
        assert retry.startswith('r1:' + job['queue'][68:] + ':' + str(counted) + ':') and \
            fields[4] == 'capture-refused', retry
        assert -3 <= int(fields[3]) - time.time() <= (1 << counted) + 1, retry
    else:
        assert retry == '', 'retry changed: ' + retry
    state = [daemon.call(m, hash_) for m in ('d.state', 'd.is_open', 'd.is_active')]
    assert state == ([0, 1, 0] if job['paused'] else [1, 1, 1]), 'state/open/active ' + repr(state)
    assert daemon.call('d.custom1', hash_) == 'label-' + job['name']
    assert daemon.call('system.retrackers.status', '', hash_) == 'finalized'
    assert daemon.call('d.custom', hash_, 'retrackers-queued') == job['queue'], 'Q lost'
    claim = daemon.call('system.retrackers.original_claim', '', hash_)
    finished = daemon.call('d.custom', hash_, 'retrackers-queue-finished')
    if completed:
        assert claim.startswith('finalized:' + job['tx'] + ':'), claim
        assert finished.startswith('qd1:' + job['tx'] + ':'), finished
    else:
        assert claim == 'none' and finished == '', (claim, finished)


def recovered(daemon, job, outcome):
    # The classified line, the owner listed and no pending receipt of the dead
    # worker's job left for the plugin to read as an abandoned transaction.
    hash_ = job['hash']
    log = daemon.directory / 'native.log'
    line = 'RR worker exit recovery: ' + hash_ + ': ' + outcome
    daemon.wait(lambda: line in log.read_text(), 'recovery after the worker died', timeout=20)
    assert hash_ in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
    keys = daemon.call('method.list_keys', '', 'rr.receipts.v1')
    assert 'wp:' + job['local'] not in keys and not [k for k in keys if k.endswith(':' + job['tx'])], keys


def worker_death_erased(daemon):
    # The worker died after capture erased the source and before the
    # candidate load: the daemon restores the original without a restart.
    job = same_hash_job(daemon, 'death-erased')
    kill_worker(daemon, job)
    recovered(daemon, job, 'rolled back; attempt 1 of 6')
    owner_restored(daemon, job, completed=False, counted=1)


def worker_death_candidate(daemon):
    # The worker died after the candidate load, before commit: the daemon
    # erases the uncommitted candidate and restores the paused original.
    job = same_hash_job(daemon, 'death-candidate', paused=True)
    load_candidate(daemon, job)
    kill_worker(daemon, job)
    recovered(daemon, job, 'rolled back; attempt 1 of 6')
    owner_restored(daemon, job, completed=False, counted=1)
    assert daemon.call('d.tracker_size', job['hash']) == 0, 'the uncommitted candidate stayed'


def worker_death_committed(daemon):
    # The worker died after commit: the daemon finishes the candidate.
    job = same_hash_job(daemon, 'death-committed')
    load_candidate(daemon, job)
    assert daemon.call('d.retrackers.commit', job['hash'], job['hash'], job['local'], job['tx']) == 'committed'
    kill_worker(daemon, job)
    recovered(daemon, job, 'finished')
    owner_restored(daemon, job, completed=True)
    assert daemon.call('d.tracker_size', job['hash']) == 1, 'the committed candidate was not kept'


def worker_death_restart(daemon):
    # The daemon died with its worker after the candidate load: startup
    # restores the original, and its saved started state really starts it.
    job = same_hash_job(daemon, 'death-restart')
    load_candidate(daemon, job)
    daemon.stop(kill=True)
    daemon.start()
    daemon.wait(lambda: job['hash'] in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')],
                'startup restoration')
    daemon.wait(lambda: daemon.call('d.is_active', job['hash']) == 1, 'restored original started', timeout=10)
    owner_restored(daemon, job, completed=False)


def worker_death_loop(daemon):
    # A worker that always dies after capture: each rollback spends one counted
    # attempt with the application's backoff, the gate waits for it, and the
    # sixth makes the job terminal, so no seventh capture stops the torrent.
    user = 'loopuser'
    job = same_hash_job(daemon, 'death-loop', user=user)
    hash_, queue = job['hash'], job['queue'][68:]
    dispatch = lambda: daemon.call('system.retrackers.dispatcher_start', '', user)
    for attempt in range(1, 7):
        if attempt > 1:
            job = same_hash_again(daemon, job, user)
        kill_worker(daemon, job)
        recovered(daemon, job, 'rolled back; attempt %d of 6' % attempt)
        assert [daemon.call(m, hash_) for m in ('d.state', 'd.is_open', 'd.is_active')] == [1, 1, 1]
        retry = daemon.call('d.custom', hash_, 'retrackers-retry')
        if attempt == 6:
            assert retry == f'r1:{queue}:6:0:capture-refused', retry
            break
        assert retry.startswith(f'r1:{queue}:{attempt}:') and retry.endswith(':capture-refused'), retry
        due = int(retry.split(':')[3])
        if time.time() < due - .5:
            assert dispatch() == 'idle', f'attempt {attempt}: pass launched before the counted retry was due'
        while time.time() <= due:
            time.sleep(.2)
        daemon.wait(lambda: dispatch() == 'spawned', f'attempt {attempt}: pass after the due time', timeout=5)
    log = (daemon.directory / 'native.log').read_text()
    assert 'rolled back; attempt 6 of 6, retries exhausted' in log, log[-2000:]
    assert 'retries exhausted' in daemon.call('d.message', hash_)
    # Terminal: the gate launches nothing more and the torrent keeps seeding.
    for _ in range(3):
        assert dispatch() == 'idle', 'terminal job dispatched again'
        time.sleep(1)
    assert [daemon.call(m, hash_) for m in ('d.state', 'd.is_open', 'd.is_active')] == [1, 1, 1]
    assert log.count('RR worker exit recovery: ' + hash_) == 6


def worker_death_partial(daemon):
    # A worker that dies with a partial capsule leaves its claim held for
    # startup: the daemon says so instead of waiting mutely.
    user = 'partialuser'
    digest = dispatcher_actor(daemon, user)
    hash_ = daemon.fixture('death-partial')
    marker = daemon.call('d.retrackers.enqueue_original', hash_, daemon.call('d.local_id', hash_), digest, '1')
    tx, incarnation = marker.rsplit(':', 1)[1], daemon.call('d.incarnation', hash_)
    assert daemon.call('system.retrackers.worker_start', '', hash_, tx, incarnation, user) == 'spawned'
    partial = daemon.session / '.retrackers-migration' / (hash_ + '.rollback.torrent')
    partial.write_bytes(b'partial captured snapshot')
    partial.chmod(0o600)
    actors = daemon.directory / 'actor.log'
    daemon.wait(lambda: actors.exists() and '/update.php ' + hash_ in actors.read_text(), 'worker launch')
    pid = re.search(r' pid=(\d+)$', [line for line in actors.read_text().splitlines()
                                      if '/update.php ' + hash_ in line][0]).group(1)
    docker('exec', daemon.name, 'sh', '-c', 'kill -9 ' + pid)
    log = daemon.directory / 'native.log'
    line = 'RR worker exit recovery held: ' + hash_ + ': partial capture publication'
    daemon.wait(lambda: line in log.read_text(), 'a visible hold', timeout=20)
    assert daemon.call('d.hash', hash_) == hash_
    assert daemon.call('system.retrackers.original_claim', '', hash_) == 'held'


def worker_death_reprocessed(daemon):
    # The same after an earlier completed job left an ordinary owner pointer:
    # the uncommitted candidate is no owner, so its erase leaves the pointer.
    job = same_hash_job(daemon, 'death-reprocessed', prior=True)
    load_candidate(daemon, job)
    kill_worker(daemon, job)
    recovered(daemon, job, 'rolled back; attempt 1 of 6')
    owner_restored(daemon, job, completed=False, counted=1)


def capture_phase(daemon, phase, stop):
    # A stop or crash at one phase of a same-hash capture: shutdown neither
    # crashes nor loses another torrent's unsaved change, and after one start
    # the original has its prior state, or the committed candidate is active.
    others = []
    for index in range(6):
        name = 'phase-other-' + str(index)
        (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
        others.append(daemon.fixture(name))
    crash = phase in ('intent', 'quiesced')
    job = same_hash_job(daemon, 'phase-' + phase, crash=crash)
    if phase in ('candidate', 'committed'):
        load_candidate(daemon, job)
    if phase == 'committed':
        assert daemon.call('d.retrackers.commit', job['hash'], job['hash'], job['local'], job['tx']) == 'committed'
    if stop:
        for index, hash_ in enumerate(others):
            daemon.call('d.custom.set', hash_, 'phase-mark', 'unsaved-' + str(index))
        daemon.stop()  # Asserts a clean exit.
    elif crash:
        docker('rm', '-f', daemon.name)  # The test cut already ended the daemon.
    else:
        daemon.stop(kill=True)
    daemon.cut = ''
    daemon.start()
    if stop:
        marks = [daemon.call('d.custom', hash_, 'phase-mark') for hash_ in others]
        assert marks == ['unsaved-' + str(index) for index in range(6)], 'shutdown save lost: ' + repr(marks)
    hash_ = job['hash']
    daemon.wait(lambda: hash_ in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')],
                'restoration after start')
    daemon.wait(lambda: daemon.call('d.is_active', hash_) == 1, 'restored owner started', timeout=15)
    owner_restored(daemon, job, completed=phase == 'committed')
    assert daemon.call('d.tracker_size', hash_) == (1 if phase == 'committed' else 0)


def retry_cleared_dequeue(daemon):
    # A job that waited and then completed leaves no retry receipt behind.
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    hash_ = daemon.fixture('retry-cleared', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    wait = f'r1:{queue}:1:{int(time.time()) + 60}:source-not-ready'
    assert daemon.call('d.retrackers.defer_original', hash_, tx, incarnation, queue, '', wait) == 'cancelled'
    marker = daemon.call('d.retrackers.enqueue_original', hash_, daemon.call('d.local_id', hash_), '0' * 64, '0')
    tx = marker.rsplit(':', 1)[1]
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == wait
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    assert daemon.call('d.retrackers.dequeue_original', hash_, tx, incarnation, queue) == 'dequeued'
    assert daemon.call('d.custom', hash_, 'retrackers-queued') == ''
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == '', 'retry kept after completion'
    daemon.stop()
    daemon.start()
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == ''





def immediate_shutdown(daemon):
    # Latest upstream NetworkConfig owns a delayed notification. Shutdown
    # must drain it, including a new mutation immediately before SIGINT.
    daemon.call('network.block.ipv6.set', '', 0)
    daemon.stop()
    daemon.start()
    daemon.call('network.block.ipv6.set', '', 1)
    docker('kill', '--signal', 'SIGINT', daemon.name)
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false', 'immediate normal shutdown')
    assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '0'
    docker('rm', daemon.name)
    daemon.start()



def move_sync_failure(daemon):
    name = 'move-sync-failure'
    (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    h = daemon.fixture(name)
    daemon.wait(lambda: daemon.call('d.complete', h) == 1, 'Move sync complete')
    daemon.call('d.save_full_session', h)
    daemon.wait(lambda: b'8:completei1e' in (daemon.session / (h + '.torrent.rtorrent')).read_bytes(),
                'complete session before sync failure')
    enqueue = lambda: daemon.call('d.autotools.move_enqueue', h, 'moveuser')
    expect_fault(enqueue, 'enqueue refused')
    record = daemon.session / '.rutorrent-stop-intents' / (h + '.move')
    original = record.read_bytes()
    q = original.decode().split(':')[2]
    # A visible record after failed directory sync is still not durable
    # admission; idempotent retry must pass the same sync boundary.
    expect_fault(enqueue, 'enqueue refused')
    assert record.read_bytes() == original
    daemon.call('d.message.set', h, '')
    assert 'session-storage-failed' in daemon.call('d.message', h)
    daemon.stop(kill=True)
    daemon.cut = ''
    daemon.start()
    assert enqueue() == 'exists:' + q
    assert daemon.call('d.message', h) == ''
    assert record.read_bytes() == original


def move_publication_crash(daemon, after=False, finish=False):
    name = 'move-publication'
    (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    h = daemon.fixture(name)
    daemon.wait(lambda: daemon.call('d.complete', h) == 1, 'Move publication complete')
    daemon.call('d.save_full_session', h)
    daemon.wait(lambda: b'8:completei1e' in (daemon.session / (h + '.torrent.rtorrent')).read_bytes(),
                'complete session before record publication cut')
    q = daemon.call('d.autotools.move_enqueue', h, 'moveuser')[7:] if finish else None
    try:
        if finish:
            daemon.call('d.autotools.move_finish', h, q)
        else:
            daemon.call('d.autotools.move_enqueue', h, 'moveuser')
    except (OSError, RuntimeError):
        pass
    else:
        raise AssertionError('Move publication cut not reached')
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false', 'record cut exit')
    docker('rm', daemon.name)
    record = daemon.session / '.rutorrent-stop-intents' / (h + '.move')
    assert record.exists() == (after and not finish)
    daemon.cut = ''
    daemon.start()
    state = daemon.call('system.autotools.move_state', '', h)
    assert state.startswith('queued:') if after and not finish else state == 'none'
    assert not list(record.parent.glob(h + '.move.*.tmp'))
    assert (daemon.directory / 'dl' / name).read_bytes() == b'xxxxxxxx'


def move_claim_crash(daemon, supersede=False):
    h, q = move_complete(daemon, 'move-claim-cut')
    daemon.call('d.save_full_session', h)
    daemon.wait(lambda: b'8:completei1e' in (daemon.session / (h + '.torrent.rtorrent')).read_bytes(), 'claim source save')
    job = 'e' * 32 if supersede else q
    try:
        if supersede:
            daemon.call('d.stop_close_claim', h, job)
        else:
            daemon.call('d.autotools.move_begin', h, q, daemon.call('d.incarnation', h))
    except (OSError, RuntimeError):
        pass
    else:
        raise AssertionError('Move claim cut not reached')
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false', 'claim cut exit')
    token = (daemon.session / '.rutorrent-stop-intents' / (h + '.claim')).read_text().splitlines()[0]
    docker('rm', daemon.name)
    daemon.cut = ''
    daemon.start()
    assert daemon.call('d.stop_close_claim_held', h) == token
    if supersede:
        assert daemon.call('system.autotools.move_dispatch', '', 'moveuser') == 'idle'
        assert daemon.call('system.autotools.move_state', '', h) == 'none'
        assert 'superseded-by-user' in daemon.call('d.message', h)
        daemon.call('d.message.set', h, '')
        assert daemon.call('d.message', h) == ''
    else:
        result = daemon.call('d.autotools.move_begin', h, q, daemon.call('d.incarnation', h))
        assert result.startswith('active|' + token + '|')
        assert [daemon.call(method, h) for method in ('d.state', 'd.is_open', 'd.is_active')] == [0, 0, 0]
    assert (daemon.directory / 'dl' / 'move-claim-cut').read_bytes() == b'xxxxxxxx'


def move_no_adopter(daemon):
    # Production-image compatible: no compiler, replacement actor or test cut.
    control = daemon.fixture('move-no-adopter-control', start=False)
    pid = daemon.call('system.pid')
    methods = set(daemon.call('system.listMethods'))
    assert 'd.autotools.move_adopt' not in methods, 'removed Move adopter remains registered'
    required = {'system.autotools.move_queue', 'system.autotools.move_state',
                'system.autotools.move_owner', 'system.autotools.move_dispatch',
                'system.autotools.move_reset', 'd.autotools.move_enqueue',
                'd.autotools.move_begin', 'd.autotools.move_defer',
                'd.autotools.move_finish', 'd.autotools.move_cancel'}
    assert required <= methods, 'current Move queue capability was removed'
    assert daemon.call('system.autotools.move_queue', '') == 1
    try:
        daemon.call('d.autotools.move_adopt', control, 'a' * 32, 'moveuser')
    except xmlrpc.client.Fault as error:
        assert error.faultCode == -506, 'removed method failed for a reason other than absence'
    else:
        raise AssertionError('removed Move adopter still callable')
    assert daemon.call('system.pid') == pid
    assert daemon.call('d.hash', control) == control
    assert daemon.call('d.state', control) == 0


def move_complete(daemon, name, user='moveuser'):
    (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    hash_ = daemon.fixture(name)
    daemon.wait(lambda: daemon.call('d.complete', hash_) == 1, 'complete Move source')
    queued = daemon.call('d.autotools.move_enqueue', hash_, user)
    assert queued.startswith('queued:'), queued
    return hash_, queued[7:]


def move_queue(daemon):
    assert daemon.call('system.autotools.move_queue', '') == 1
    incomplete = daemon.fixture('move-incomplete', start=False)
    expect_fault(lambda: daemon.call('d.autotools.move_enqueue', incomplete, 'moveuser'), 'complete')
    hash_, q = move_complete(daemon, 'move-queue')
    state = lambda: daemon.call('system.autotools.move_state', '', hash_)
    assert state().startswith('queued:' + hashlib.sha256(b'moveuser').hexdigest() + ':' + q + ':')
    assert daemon.call('d.autotools.move_enqueue', hash_, 'moveuser') == 'exists:' + q
    record = daemon.session / '.rutorrent-stop-intents' / (hash_ + '.move')
    saved = record.read_bytes()
    expect_fault(lambda: daemon.call('d.autotools.move_enqueue', hash_, 'foreignuser'), 'owner-changed')
    assert record.read_bytes() == saved
    assert daemon.call('d.custom', hash_, 'autotools-enqueue-refusal') == ''
    assert 'owner-changed' in daemon.call('d.message', hash_)
    daemon.call('d.message.set', hash_, '')
    assert record.stat().st_mode & 0o777 == 0o600
    daemon.stop()
    daemon.start()
    assert record.read_bytes() == saved
    assert state().startswith('queued:')
    i = daemon.call('d.incarnation', hash_)
    assert daemon.call('d.autotools.move_begin', hash_, q, 'f' * 32) == 'busy:incarnation-changed'
    begin = daemon.call('d.autotools.move_begin', hash_, q, i)
    assert begin.startswith('active|'), begin
    token = begin.split('|')[1]
    assert daemon.call('d.stop_close_claim_held', hash_) == token
    assert state().endswith(':' + token)
    expect_fault(lambda: daemon.call('d.autotools.move_finish', hash_, q), 'blocked by lease')
    expect_fault(lambda: daemon.call('d.erase', hash_), 'reserved')
    daemon.call('d.stop', hash_)  # A late user Stop overrides the original run receipt.
    daemon.call('d.start_if_stop_close_claim', hash_, token)
    daemon.call('d.replay_stop_close_claim', hash_, q)
    daemon.call('d.ack_stop_close_claim', hash_, q)
    assert daemon.call('d.state', hash_) == 0
    previous = ''
    wait = f'r1:{q}:0:{int(time.time()) + 30}:source-not-ready'
    assert daemon.call('d.autotools.move_defer', hash_, q, previous, wait) == 'deferred'
    previous = wait
    expect_fault(lambda: daemon.call('d.autotools.move_defer', hash_, q, '', wait), 'CAS changed')
    for count in range(1, 7):
        due = 0 if count == 6 else int(time.time()) + 60 * 2 ** (count - 1)
        retry = f'r1:{q}:{count}:{due}:preflight-refused'
        assert daemon.call('d.autotools.move_defer', hash_, q, previous, retry) == 'deferred'
        previous = retry
    assert state().startswith('terminal:')
    daemon.call('d.message.set', hash_, '')
    assert 'retries exhausted' in daemon.call('d.message', hash_)
    assert daemon.call('system.autotools.move_dispatch', '', 'moveuser') == 'idle'
    daemon.stop()
    daemon.start()
    assert state().startswith('terminal:')
    assert daemon.call('system.autotools.move_reset', '', hash_) == 'reset'
    assert state().endswith(':')
    expect_fault(lambda: daemon.call('d.autotools.move_finish', hash_, 'a' * 32), 'queue changed')
    assert daemon.call('d.autotools.move_finish', hash_, q) == 'finished'
    assert state() == 'none'
    assert not record.exists()
    assert daemon.call('d.autotools.move_finish', hash_, q) == 'none'


def move_supersede(daemon):
    hash_, q = move_complete(daemon, 'move-supersede')
    job = 'e' * 32
    receipt = daemon.call('d.stop_close_claim', hash_, job)
    assert daemon.call('system.autotools.move_state', '', hash_) == 'none'
    assert 'superseded-by-user' in daemon.call('d.message', hash_)
    daemon.call('d.release_stop_close_claim', hash_, receipt.split('|')[0])
    daemon.call('d.replay_stop_close_claim', hash_, job)
    daemon.call('d.ack_stop_close_claim', hash_, job)
    hash_, q = move_complete(daemon, 'move-direct-erase')
    record = daemon.session / '.rutorrent-stop-intents' / (hash_ + '.move')
    daemon.call('d.erase', hash_)
    assert not record.exists()



def zero_infohash_refusal(daemon):
    # libtorrent's download_add() refuses a zero info hash as input before the
    # tracker manager sees it (c923cfba1), and a non-map root as a bencode type
    # error. Verbose loads log either refusal; the daemon and others stay.
    control = daemon.fixture('zero-infohash-control', start=False)
    pid = daemon.call('system.pid')
    log = daemon.directory / 'native.log'

    def refuse(method, source, reason):
        line = 'could not create download : ' + reason
        count = lambda: log.read_text().count(line) if log.exists() else 0
        before = count()
        daemon.call(method, '', source)
        daemon.wait(lambda: count() > before, 'visible refusal: ' + reason)
        assert daemon.call('system.pid') == pid, reason + ' stopped the daemon'
        assert daemon.call('d.multicall2', '', 'main', 'd.hash=') == [[control]]

    for uri in ['magnet:?xt=urn:btih:' + 'A' * 32 + '&xt=urn:btmh:1220' + 'ab' * 32,
                'magnet:?xt=urn:btih:' + '0' * 40,
                'magnet:?xt=urn:btih:' + '%00' * 20,
                'magnet:?xt=urn:btih:' + '%30' * 40]:
        refuse('load.verbose', uri, 'Info hash is zero.')
    # Only the session API admits the metadata marker (libtorrent c13286492):
    # an external envelope is refused for it, a session one for its zero hash.
    raw = encode({'info': {'meta_download': 1, 'name': 'zero.meta', 'pieces': b'\0' * 20}})
    (daemon.directory / 'zero-envelope.torrent').write_bytes(raw)
    refuse('load.verbose', '/data/zero-envelope.torrent', 'External torrent has an internal meta-download marker.')
    for index, malformed in enumerate((b'i7e', b'le')):
        path = daemon.directory / ('malformed-root-' + str(index) + '.torrent')
        path.write_bytes(malformed)
        refuse('load.verbose', '/data/' + path.name, 'Wrong object type')
        refuse('load.raw_verbose', xmlrpc.client.Binary(malformed), 'Wrong object type')
    # Valid v1 magnets, including a hybrid's extra btmh, remain admissible.
    valid = '11' * 20
    daemon.call('load.normal', '', 'magnet:?xt=urn:btih:' + valid + '&xt=urn:btmh:1220' + 'ab' * 32)
    daemon.wait(lambda: daemon.call('d.hash', valid.upper()) == valid.upper(), 'valid hybrid magnet after refusal')
    zero = '0' * 40
    (daemon.session / (zero + '.torrent')).write_bytes(
        encode({'info': {'meta_download': 1, 'name': zero + '.meta', 'pieces': b'\0' * 20}}))
    daemon.stop()
    log.rename(daemon.directory / 'native-before-restart.log')
    daemon.start()
    daemon.wait(lambda: log.exists() and 'could not create download : Info hash is zero.' in log.read_text(),
                'visible session envelope refusal')
    assert sorted(daemon.call('d.multicall2', '', 'main', 'd.hash=')) == sorted([[control], [valid.upper()]])


def erasedata_tuple(daemon, h, nonce='a' * 32, user='eraseuser'):
    return (h, daemon.call('d.incarnation', h), '0000000000000001', user, nonce, 'b' * 64)


def erasedata_call(daemon, name, values, *extra):
    return daemon.call('system.erasedata.' + name, '', *values, *extra)


def erasedata_hash_completion(daemon, mode):
    # An internal load-tail command selects the completion branch; this is not a
    # peer-transfer fixture. Hashing itself is real and already in flight at P.
    name = 'erasedata-hash-held-' + str(mode)
    piece_length, length = 4 * 1024 * 1024, 512 * 1024 * 1024
    payload = daemon.directory / 'dl' / name
    with payload.open('wb') as stream:
        stream.truncate(length)
    info = {'length': length, 'name': name, 'piece length': piece_length,
            'pieces': hashlib.sha1(bytes(piece_length)).digest() * (length // piece_length)}
    raw = encode({'info': info})
    h = hashlib.sha1(encode(info)).hexdigest().upper()
    (daemon.directory / (name + '.torrent')).write_bytes(raw)
    control = daemon.fixture(name + '-control', start=False)
    daemon.call('load.start', '', '/data/' + name + '.torrent', 'd.hashing.set=' + str(mode))
    daemon.wait(lambda: daemon.call('d.is_hash_checking', h) == 1, 'real hash in flight')
    assert daemon.call('d.hashing', h) == mode
    assert daemon.call('d.hashing', control) == 0
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    assert daemon.call('d.is_hash_checking', h) == 1, 'P did not overlap real in-flight hashing'
    end = time.monotonic() + 30
    while time.monotonic() < end:
        state = docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip()
        assert state == 'true', 'prepared intent killed daemon during hash completion mode=' + str(mode)
        if daemon.call('d.is_hash_checking', h) == 0:
            break
        time.sleep(.05)
    else:
        raise AssertionError('held real hash did not finish')
    assert daemon.call('d.is_hash_checked', h) == 1
    assert daemon.call('d.completed_chunks', h) == daemon.call('d.size_chunks', h)
    assert daemon.call('d.is_active', h) == 0
    assert daemon.call('d.hash', control) == control
    assert erasedata_call(daemon, 'state', values) == {'phase': 'prepared', 'live_relation': 'exact'}
    # d.state.set is private to the internal command parser. Exercise only
    # public RPC activity entries; a missing private method is not a refusal.
    for method in ('d.start', 'd.try_start', 'd.resume', 'd.open'):
        expect_fault(lambda: daemon.call(method, h), 'recovery held')
    assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
    daemon.call('d.start', h)
    daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'start after exact hash hold cancellation')
    # A later user Stop remains authoritative across cancellation; refused
    # Start/Resume cannot overwrite it while the new exact P is held.
    newer = erasedata_tuple(daemon, h, nonce='d' * 32)
    assert erasedata_call(daemon, 'prepare', newer) == 'prepared'
    daemon.call('d.stop', h)
    for method in ('d.start', 'd.try_start', 'd.resume'):
        expect_fault(lambda: daemon.call(method, h), 'recovery held')
        assert [daemon.call(m, h) for m in ('d.state', 'd.is_active')] == [0, 0]
    assert erasedata_call(daemon, 'cancel', newer) == 'cancelled'
    assert [daemon.call(m, h) for m in ('d.state', 'd.is_active')] == [0, 0]
    daemon.call('d.start', h)
    daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'explicit Start after late Stop and cancellation')
    print('OBS hash completion held mode=%s complete=%s active-after-cancel=1 late-stop-preserved=1' %
          (mode, daemon.call('d.complete', h)), flush=True)


def erasedata_prepared_recheck(daemon):
    name = 'erasedata-prepared-recheck'
    (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    h = daemon.fixture(name, start=False)
    daemon.call('d.check_hash', h)
    daemon.wait(lambda: daemon.call('d.is_hash_checked', h) == 1, 'complete stopped original')
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    methods = ('d.hashing', 'd.hashing_failed', 'd.is_open', 'd.state', 'd.is_active')
    before = [daemon.call(m, h) for m in methods]
    for method in ('d.check_hash', 'd.try_start'):
        expect_fault(lambda: daemon.call(method, h), 'recovery held')
        assert [daemon.call(m, h) for m in methods] == before
        assert [h] not in daemon.call('d.multicall2', '', 'started', 'd.hash=')
    assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
    daemon.call('d.start', h)
    daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'start after refused Recheck')
    daemon.call('d.stop', h)
    # P can arrive in hash-queued after preflight but before dispatcher open.
    values = erasedata_tuple(daemon, h, nonce='c' * 32)
    command = 'system.erasedata.prepare=' + ','.join(values)
    daemon.call('method.set_key', '', 'event.download.hash_queued', 'ed-prepare', command)
    daemon.call('d.check_hash', h)
    daemon.wait(lambda: erasedata_call(daemon, 'state', values)['phase'] == 'prepared', 'queued callback prepared P')
    assert daemon.call('d.hashing', h) == 3
    assert daemon.call('d.hashing_failed', h) == 0
    assert daemon.call('d.is_hash_checking', h) == 0
    assert daemon.call('d.is_open', h) == 0
    daemon.call('method.set_key', '', 'event.download.hash_queued', 'ed-prepare')
    assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
    daemon.wait(lambda: daemon.call('d.is_hash_checked', h) == 1, 'pending hash resumes after P cancellation')
    assert daemon.call('d.hashing_failed', h) == 0
    print('OBS prepared Recheck and queued-before-P cancellation both recover without manual stop', flush=True)


def erasedata_held_cancel(daemon, erase_hook=False):
    name = 'erasedata-held-cancel' + ('-erase' if erase_hook else '')
    (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    h = daemon.fixture(name, start=True)
    daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'original active before durable P')
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    with (daemon.directory / 'test.rc').open('a') as rc:
        rc.write('\nmethod.set_key=event.download.inserted,ed-generic,"d.custom1.set=generic"\n')
        rc.write('method.set_key=event.download.inserted_session,ed-session,"d.custom2.set=session"\n')
        if erase_hook:
            rc.write('method.set_key=event.download.inserted,zz-ed-erase,"d.erase="\n')
    daemon.stop(kill=True)
    daemon.start()
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'held session restored')
    assert [daemon.call('d.custom' + str(n), h) for n in (1, 2)] == ['', '']
    for view in ('default', 'name'):
        assert [h] not in daemon.call('d.multicall2', '', view, 'd.hash=')
    wrong = (*values[:4], 'd' * 32, values[5])
    expect_fault(lambda: erasedata_call(daemon, 'cancel', wrong), 'intent mismatch')
    assert daemon.call('d.custom1', h) == ''
    assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
    if erase_hook:
        assert daemon.call('d.multicall2', '', 'main', 'd.hash=') == []
        assert daemon.call('system.pid') > 0
        print('OBS held cancel generic hook ordinary-erased without own-lock collision or session-hook fallthrough', flush=True)
        return
    assert [daemon.call('d.custom' + str(n), h) for n in (1, 2)] == ['generic', 'session']
    for view in ('default', 'name', 'stopped'):
        assert [h] in daemon.call('d.multicall2', '', view, 'd.hash='), 'cancel did not initialize view ' + view
    assert [daemon.call(m, h) for m in ('d.state', 'd.is_open', 'd.is_active')] == [0, 0, 0]
    daemon.stop(kill=True)
    daemon.start()
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'cold restart immediately after cancel')
    assert [daemon.call(m, h) for m in ('d.state', 'd.is_active')] == [0, 0]
    # Ordinary in-process P cancellation must not replay the insertion again.
    daemon.call('d.custom1.set', h, 'consumed')
    newer = erasedata_tuple(daemon, h, nonce='e' * 32)
    assert erasedata_call(daemon, 'prepare', newer) == 'prepared'
    assert erasedata_call(daemon, 'cancel', newer) == 'cancelled'
    assert daemon.call('d.custom1', h) == 'consumed'
    daemon.call('d.start', h)
    daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'normal start after held cancellation')
    print('OBS held cancel views and insertion events restored once, run intent remains stopped', flush=True)


def view_filter_reentrant(daemon):
    survivor = daemon.fixture('view-filter-control', start=False)
    pid = daemon.call('system.pid')
    daemon.call('method.insert', '', 'ed.filter.armed', 'value', 0)
    expression = 'branch=ed.filter.armed=,"cat=\\\"$d.erase=\\\",MARK",cat=1'
    for mode in ('single', 'bulk', 'filtered', 'insertion'):
        daemon.call('ed.filter.armed.set', '', 0)
        view = 'ed-erasing-filter-' + mode
        daemon.call('view.add', '', view)
        daemon.call('view.filter', '', view, expression)
        h = daemon.fixture('view-filter-reentrant-' + mode, start=False)
        state = [daemon.call(m, h) for m in ('d.state', 'd.is_open', 'd.is_active')]
        daemon.call('ed.filter.armed.set', '', 1)
        if mode == 'single': daemon.call('view.filter_download', h, view)
        if mode == 'bulk': daemon.call('view.filter_all', '', view)
        if mode == 'filtered':
            assert daemon.call('d.multicall.filtered', '', view, expression, 'd.hash=') == []
        if mode == 'insertion':
            # Reload under the armed filter. Its erase must be refused while
            # the fresh download still completes the ordinary factory tail.
            torrent_file = daemon.directory / ('view-filter-reentrant-' + mode + '.torrent')
            metainfo = torrent_file.read_bytes()
            daemon.call('d.erase', h)
            # Erase removes the tied input; restore it before testing the load.
            # A new path avoids FileStatusCache's unchanged size/second-mtime
            # suppression of a same-path reload within the same second.
            torrent_file = torrent_file.with_name(torrent_file.stem + '-reload.torrent')
            torrent_file.write_bytes(metainfo)
            daemon.call('load.normal', '', '/data/' + torrent_file.name)
            daemon.wait(lambda: daemon.call('d.hash', h) == h, 'guarded filter insertion')
        assert daemon.call('system.pid') == pid
        assert sorted(daemon.call('d.multicall2', '', 'main', 'd.hash=')) == sorted([[survivor], [h]])
        assert [daemon.call(m, h) for m in ('d.state', 'd.is_open', 'd.is_active')] == state
        assert daemon.call('d.hash', survivor) == survivor
        rows = daemon.call('d.multicall2', '', view, 'd.hash=')
        # filter_by only reads; the mutating filter routes hide a refused item.
        assert ([h] in rows) == (mode == 'filtered'), (mode, rows)
        daemon.call('ed.filter.armed.set', '', 0)
        daemon.call('view.filter', '', view, 'cat=1')
        daemon.call('d.erase', h)
        print('OBS view erasing filter mode=%s refuses erase and retains both downloads' % mode,
              flush=True)

    for inner in ('d.multicall2', 'd.multicall.filtered'):
        daemon.call('ed.filter.armed.set', '', 0)
        h = daemon.fixture('view-filter-nested-' + inner, start=False)
        view = 'ed-nested-' + inner
        daemon.call('view.add', '', view)
        arguments = view + (',cat=1' if inner.endswith('filtered') else '')
        daemon.call('method.insert', '', 'ed.nested.' + inner, 'simple',
                    inner + '=' + arguments + ',d.erase=,d.hash=;cat=MARK')
        daemon.call('view.filter', '', view,
                    'branch=ed.filter.armed=,ed.nested.' + inner + '=,cat=1')
        daemon.call('ed.filter.armed.set', '', 1)
        daemon.call('view.filter_download', h, view)
        assert daemon.call('system.pid') == pid
        assert sorted(daemon.call('d.multicall2', '', 'main', 'd.hash=')) == sorted([[survivor], [h]])
        assert [h] not in daemon.call('d.multicall2', '', view, 'd.hash=')
        assert [daemon.call(m, h) for m in ('d.state', 'd.is_open', 'd.is_active')] == [0, 0, 0]
        daemon.call('ed.filter.armed.set', '', 0)
        daemon.call('view.filter', '', view, 'cat=1')
        daemon.call('d.erase', h)
        print('OBS nested %s cannot bypass the outer filter refusal' % inner, flush=True)


def view_sort_reentrant(daemon, only_current=False):
    daemon.call('method.insert', '', 'ed.erase.left', 'simple', 'cat="$d.erase=",0')
    daemon.call('method.insert', '', 'ed.erase.right', 'simple', 'cat="$d.erase=",1')
    modes = ('current-left', 'current-right') if only_current else ('new-left', 'new-right', 'current-left', 'current-right')
    for mode in modes:
        a = daemon.fixture('view-sort-a-' + mode, start=False)
        b = daemon.fixture('view-sort-b-' + mode, start=False)
        view = 'ed-erasing-sort-' + mode
        daemon.call('view.add', '', view)
        daemon.call('view.filter', '', view, 'cat=1')
        before = daemon.call('d.multicall2', '', view, 'd.hash=')
        states = {h: [daemon.call(m, h) for m in ('d.state', 'd.is_open', 'd.is_active')] for h in (a, b)}
        assert sorted(before) == sorted([[a], [b]]), (before, a, b, daemon.call('d.multicall2', '', 'main', 'd.hash='))
        # A non-mutating comparator preserves stable order.
        daemon.call('view.sort_current', '', view, 'false=')
        daemon.call('view.sort', '', view)
        assert daemon.call('d.multicall2', '', view, 'd.hash=') == before
        comparison = ('less=ed.erase.left=,cat=1' if mode.endswith('left')
                      else 'less=cat=0,ed.erase.right=')
        if mode.startswith('new'):
            daemon.call('view.set_not_visible', a, view)
            daemon.call('view.sort_new', '', view, comparison)
            daemon.call('view.set_visible', a, view)
        else:
            daemon.call('view.sort_current', '', view, comparison)
            daemon.call('view.sort', '', view)
        assert daemon.call('system.pid') > 0
        assert sorted(daemon.call('d.multicall2', '', 'main', 'd.hash=')) == sorted([[a], [b]])
        assert sorted(daemon.call('d.multicall2', '', view, 'd.hash=')) == sorted([[a], [b]])
        assert {h: [daemon.call(m, h) for m in ('d.state', 'd.is_open', 'd.is_active')] for h in (a, b)} == states
        print('OBS view erasing comparator mode=%s refuses erase and retains both downloads' % mode, flush=True)
        daemon.call('view.sort_new', '', view, 'false=')
        daemon.call('view.sort_current', '', view, 'false=')
        daemon.call('d.erase', a)
        daemon.call('d.erase', b)


def view_filter_erases_other(daemon):
    first = daemon.fixture('filter-first', start=False)
    erased = daemon.fixture('filter-erased', start=False)
    survivor = daemon.fixture('filter-survivor', start=False)
    daemon.call('view.add', '', 'other')
    # A nested filtered multicall must not bypass the outer filter's lock.
    # The attempted erase is refused before the callback's next command.
    daemon.call('method.insert', '', 'test.other', 'simple',
                'd.multicall.filtered=main,"equal=d.hash=,cat=' + erased + '",d.erase=;d.custom.set=visited,yes;cat=1')
    daemon.call('view.filter', '', 'other', 'test.other=')
    assert daemon.call('d.multicall2', '', 'other', 'd.hash=') == []
    assert daemon.call('d.multicall2', '', 'main', 'd.hash=', 'd.custom=visited') == [
        [first, ''], [erased, ''], [survivor, '']]
    assert daemon.call('system.pid') > 0


def view_refusal_preserves_native_state(daemon):
    survivor = daemon.fixture('view-refusal-survivor', start=False)
    pid = daemon.call('system.pid')
    job = 'c' * 32
    operations = ('d.stop=', 'd.pause=', 'd.close=', 'd.close.directly=',
                  'd.try_close=', 'd.stop_claim=', 'view.set_visible=stopped',
                  'd.stop_close_claim=' + job, 'd.start=')
    getters = ('d.state', 'd.is_open', 'd.is_active', 'd.hashing_failed', 'd.stop_generation')
    refusal = "Caught exception: 'View filter and sort commands cannot change views or downloads.'."
    for index, operation in enumerate(operations):
        starting = operation == 'd.start='
        h = daemon.fixture('view-refusal-' + str(index), start=not starting)
        if starting:
            daemon.call('d.hashing_failed.set', h, 1)
        else:
            daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'active refusal target')
        before = [daemon.call(method, h) for method in getters]
        assert daemon.call('d.stop_close_claim_state', h, job) == 'absent'
        log = daemon.directory / 'native.log'
        offset = log.stat().st_size
        method, view = 'test.view.refusal.' + str(index), 'native-refusal-' + str(index)
        # The real catch command exposes the exact refusal in the errors log.
        # A successful operation would run the forbidden tail marker.
        daemon.call('method.insert', '', method, 'simple',
                    'd.custom1.set=entered;catch="' + operation + ';d.custom2.set=after";cat=1')
        daemon.call('view.add', '', view)
        daemon.call('view.filter', '', view,
                    'branch="equal=d.hash=,cat=' + h + '",' + method + '=,cat=1')
        messages = log.read_bytes()[offset:].decode(errors='replace')
        assert refusal in messages, (operation, messages)
        assert daemon.call('d.custom1', h) == 'entered', operation
        assert daemon.call('d.custom2', h) == '', operation
        assert [daemon.call(method, h) for method in getters] == before, operation
        assert daemon.call('d.stop_close_claim_state', h, job) == 'absent', operation
        assert daemon.call('system.pid') == pid
        assert daemon.call('d.hash', survivor) == survivor
        assert sorted(daemon.call('d.multicall2', '', 'main', 'd.hash=')) == sorted([[survivor], [h]])
        daemon.call('view.filter', '', view, 'cat=1')
        daemon.call('d.erase', h)
        print('OBS filter refusal preserves native state and claim for ' + operation, flush=True)


def view_events_replace_their_commands(daemon):
    survivor = daemon.fixture('event-replace-survivor', start=False)
    pid = daemon.call('system.pid')
    daemon.call('method.insert', '', 'test.event.tail', 'string', '')
    modes = ('bulk-removed', 'bulk-added', 'filter-removed', 'filter-added',
             'set-visible', 'set-not-visible', 'erase')
    for mode in modes:
        a = daemon.fixture('event-replace-a-' + mode, start=False)
        b = daemon.fixture('event-replace-b-' + mode, start=False)
        view = 'event-replace-' + mode
        daemon.call('view.add', '', view)
        added = mode in ('bulk-added', 'filter-added', 'set-visible')
        if not added:
            daemon.call('view.set_not_visible', survivor, view)
        if added:
            daemon.call('view.set_not_visible', a, view)
            daemon.call('view.set_not_visible', b, view)
        if mode == 'filter-removed':
            daemon.call('view.filter', '', view, 'false=')
            daemon.call('view.set_visible', a, view)
            daemon.call('view.set_visible', b, view)
        event = 'view.event_added' if added else 'view.event_removed'
        daemon.call('test.event.tail.set', '', '')
        command = (event + '=' + view + ',"cat=0";'
                   'test.event.tail.set="$cat=$test.event.tail=,x";cat=' + 'x' * 1024)
        daemon.call(event, '', view, command)
        if mode == 'bulk-removed':
            daemon.call('view.filter', '', view, 'false=')
        elif mode == 'bulk-added':
            daemon.call('view.filter', '', view, 'cat=1')
        elif mode.startswith('filter-'):
            daemon.call('view.filter_download', a, view)
        elif mode == 'set-visible':
            daemon.call('view.set_visible', a, view)
        elif mode == 'set-not-visible':
            daemon.call('view.set_not_visible', a, view)
        else:
            daemon.call('d.erase', a)
        expected = 'xx' if mode.startswith('bulk-') else 'x'
        assert daemon.call('test.event.tail') == expected, mode
        assert daemon.call('system.pid') == pid
        assert daemon.call('d.hash', survivor) == survivor
        assert daemon.call('d.hash', b) == b
        if mode != 'erase':
            assert daemon.call('d.hash', a) == a
        daemon.call('view.event_added', '', view, '')
        daemon.call('view.event_removed', '', view, '')
        if mode != 'erase':
            daemon.call('d.erase', a)
        daemon.call('d.erase', b)
        print('OBS self-replacing view event retains command storage mode=' + mode, flush=True)


def view_add_refused(daemon):
    # An event handler that adds a view while a download is inserted or erased
    # ends the daemon with upstream's internal error (#2055), visibly.
    def refused(trigger):
        try:
            trigger()
        except (OSError, RuntimeError):
            pass
        daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                    'internal error exit')
        logs = docker('logs', daemon.name, check=False)
        assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '255'
        assert 'an event handler added a view while a download was inserted or erased' in logs.stdout + logs.stderr
        docker('rm', daemon.name)
        daemon.start()

    target = daemon.fixture('view-add-erase', start=False)
    daemon.call('view.add', '', 'owner')
    daemon.call('view.event_removed', '', 'owner', 'view.add=callback-removed')
    refused(lambda: daemon.call('d.erase', target))
    # A view created on event.download.closed inside d.erase.
    target = daemon.fixture('view-add-closed', start=True)
    daemon.call('method.set_key', '', 'event.download.closed', 'late-add', 'view.add=callback-closed')
    refused(lambda: daemon.call('d.erase', target))
    daemon.call('view.add', '', 'owner')
    daemon.call('view.event_added', '', 'owner', 'view.add=callback-added')
    (daemon.directory / 'view-add-insert.torrent').write_bytes(encode({'info': {
        'length': 8, 'name': 'view-add-insert', 'piece length': 16384,
        'pieces': hashlib.sha1(b'xxxxxxxx').digest()}}))
    refused(lambda: daemon.call('load.normal', '', '/data/view-add-insert.torrent'))


def insertion_event_erases(daemon):
    survivor = daemon.fixture('event-survivor', start=False)
    daemon.call('method.insert', '', 'test.inserted', 'value', 0)
    daemon.call('method.set_key', '', 'event.download.inserted', 'test-erase', 'test.inserted.set=1;d.erase=')
    info = {'length': 8, 'name': 'event-erased', 'piece length': 16384,
            'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
    (daemon.directory / 'event.torrent').write_bytes(encode({'info': info}))
    daemon.call('load.normal', '', '/data/event.torrent')
    daemon.wait(lambda: daemon.call('test.inserted') == 1, 'erasing insertion callback')
    # A later asynchronous load is the positive witness that the load finished.
    daemon.call('method.set_key', '', 'event.download.inserted', 'test-erase', '')
    witness = daemon.fixture('event-witness', start=False)
    assert daemon.call('d.multicall2', '', 'main', 'd.hash=') == [[survivor], [witness]]


def load_commands_erase(daemon, one_string=False):
    survivor = daemon.fixture('load-survivor', start=False)
    info = {'length': 8, 'name': 'load-erased', 'piece length': 16384,
            'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
    (daemon.directory / 'load.torrent').write_bytes(encode({'info': info}))
    # Commands after the erase, in a later argument or later in the same
    # ';'-separated argument, must not run on the freed download.
    commands = ['d.erase=;d.custom1.set=after;d.name='] if one_string else ['d.erase=', 'd.name=']
    daemon.call('load.normal', '', '/data/load.torrent', *commands)
    witness = daemon.fixture('load-witness', start=False)
    assert daemon.call('d.multicall2', '', 'main', 'd.hash=') == [[survivor], [witness]]


def erasedata_cancel_view_filter(daemon):
    h = daemon.fixture('erasedata-cancel-view-filter', start=False)
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    with (daemon.directory / 'test.rc').open('a') as rc:
        rc.write('\nmethod.insert=ed.filter.armed,value,0\n')
        rc.write('view.add=ed-erasing-filter\n')
        rc.write('view.filter=ed-erasing-filter,"branch=ed.filter.armed=,d.erase=,cat=1"\n')
    daemon.stop(kill=True)
    daemon.start()
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'held session before erasing view filter')
    daemon.call('ed.filter.armed.set', '', 1)
    assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
    assert daemon.call('system.pid') > 0
    assert daemon.call('d.multicall2', '', 'main', 'd.hash=') == [[h]]
    assert daemon.call('d.multicall2', '', 'ed-erasing-filter', 'd.hash=') == []
    assert [daemon.call(m, h) for m in ('d.state', 'd.is_open', 'd.is_active')] == [0, 0, 0]
    assert not (daemon.session / '.rutorrent-stop-intents' / (h + '.erasedata')).exists()
    daemon.call('ed.filter.armed.set', '', 0)
    daemon.call('view.filter_all', '', 'ed-erasing-filter')
    assert daemon.call('d.multicall2', '', 'ed-erasing-filter', 'd.hash=') == [[h]]
    print('OBS exact cancel retains stopped target after refused filter erase', flush=True)


def erasedata_finished_deferred(daemon, last_hash, only_unknown=False):
    compile_fixture(daemon, 'payload-peer.cc', 'payload-peer')
    daemon.call('pieces.hash.on_completion.set', '', int(last_hash))
    daemon.call('method.set_key', '', 'event.download.finished', 'ed-finished-observed',
                'd.custom3.set="$cat=$d.custom3=,x"')
    control = daemon.fixture('erasedata-finished-control', start=False)
    operations = ('unknown',) if only_unknown else ('running', 'stop', 'close', 'pause', 'hook-pause', 'hook-close', 'unknown')
    for index, operation in enumerate(operations):
        name = 'erasedata-finished-' + str(int(last_hash)) + '-' + operation
        payload = bytes(range(256)) * 512
        piece_length = 16384
        info = {'name': name, 'length': len(payload), 'piece length': piece_length,
                'pieces': b''.join(hashlib.sha1(payload[i:i + piece_length]).digest()
                                   for i in range(0, len(payload), piece_length))}
        h = hashlib.sha1(encode(info)).hexdigest().upper()
        (daemon.directory / (name + '.torrent')).write_bytes(encode({'info': info}))
        (daemon.directory / (name + '.seed')).write_bytes(payload)
        daemon.call('load.start', '', '/data/' + name + '.torrent')
        daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'synthetic download active')
        prefix = daemon.directory / name
        docker('exec', '-d', daemon.name, '/data/payload-peer', '/data/' + name + '.seed',
               h, str(piece_length), str(45620 + index), '/data/' + name)
        daemon.wait(lambda: prefix.with_suffix('.ready').exists(), 'payload fixture ready')
        daemon.call('add_peer', h, '127.0.0.1:' + str(45620 + index))
        daemon.wait(lambda: prefix.with_suffix('.requested').exists(), 'real peer request before P')
        assert daemon.call('d.completed_chunks', h) == 0
        assert daemon.call('d.complete', h) == 0
        values = erasedata_tuple(daemon, h)
        assert erasedata_call(daemon, 'prepare', values) == 'prepared'
        intent = daemon.session / '.rutorrent-stop-intents' / (h + '.erasedata')
        if operation == 'unknown': intent.chmod(0o644)
        temporary = prefix.with_suffix('.release-tmp')
        temporary.write_bytes(b'release\n')
        os.replace(temporary, prefix.with_suffix('.release'))
        daemon.wait(lambda: daemon.call('d.completed_chunks', h) == daemon.call('d.size_chunks', h),
                    'actual payload hash completion under P')
        reason = ('deferred completion admission unavailable' if operation == 'unknown' else 'recovery held')
        daemon.wait(lambda: reason in daemon.call('d.message', h),
                    'actual received-finished callback retained on ' + operation)
        if operation == 'unknown': intent.chmod(0o600)
        assert daemon.call('d.custom3', h) == ''
        assert daemon.call('d.complete', h) == 0
        assert erasedata_call(daemon, 'state', values)['phase'] == 'prepared'
        if operation == 'stop': daemon.call('d.stop', h)
        if operation in ('close', 'pause'): daemon.call('d.' + operation, h)
        if operation.startswith('hook-'):
            daemon.call('method.set_key', '', 'event.download.finished', 'zz-ed-finished-user',
                        'd.' + operation[5:] + '=')
        # Idempotent preparation and a wrong tuple cannot replace or consume
        # the Stop snapshot belonging to the original successful prepare.
        assert erasedata_call(daemon, 'prepare', values) == 'prepared'
        wrong = list(values); wrong[4] = 'f' * 32
        expect_fault(lambda: erasedata_call(daemon, 'cancel', wrong), 'intent mismatch')
        assert erasedata_call(daemon, 'state', values)['phase'] == 'prepared'
        assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
        if operation in ('stop', 'close', 'pause'):
            expected_held = [int(operation != 'close'), int(operation != 'stop'), 0]
            assert [daemon.call(m, h) for m in ('d.is_open', 'd.state', 'd.is_active')] == expected_held
            assert daemon.call('d.custom3', h) == ''
            daemon.call('d.start' if operation == 'stop' else 'd.resume', h)
        daemon.wait(lambda: daemon.call('d.custom3', h) == 'x', 'deferred finish replay exactly once')
        expected_state = int(not operation.startswith('hook-'))
        daemon.wait(lambda: daemon.call('d.is_active', h) == expected_state,
                    'current activity intent after deferred finish')
        assert daemon.call('d.state', h) == 1
        assert daemon.call('d.is_open', h) == int(operation != 'hook-close')
        assert daemon.call('d.complete', h) == 1
        assert daemon.call('d.hash', control) == control
        assert prefix.with_suffix('.done').exists()
        assert not prefix.with_suffix('.error').exists()
        expect_fault(lambda: erasedata_call(daemon, 'cancel', values), 'missing intent')
        assert daemon.call('d.custom3', h) == 'x'
        print('OBS real deferred finish last-hash=%s operation=%s hook=x state=%s' %
              (int(last_hash), operation, expected_state), flush=True)
        if operation.startswith('hook-'):
            daemon.call('method.set_key', '', 'event.download.finished', 'zz-ed-finished-user')
            daemon.call('d.resume', h)
            daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'explicit resume after finished-hook command')
            assert daemon.call('d.custom3', h) == 'x'
        fresh = erasedata_tuple(daemon, h)
        assert erasedata_call(daemon, 'prepare', fresh) == 'prepared'
        assert erasedata_call(daemon, 'cancel', fresh) == 'cancelled'
        assert daemon.call('d.is_active', h) == 1
        daemon.call('d.erase', h)


def erasedata_prepare_refusal(daemon):
    h = daemon.fixture('erasedata-prepare-refusal', start=False)
    values = erasedata_tuple(daemon, h)
    job = 'e' * 32
    receipt = daemon.call('d.stop_close_claim', h, job)
    claim = receipt.split('|')[0]
    assert re.fullmatch(r'[0-9a-f]{32}:[0-9a-f]{16}', claim), receipt
    assert erasedata_call(daemon, 'prepare', values) == 'refused:independent-file-operation-owner'
    assert erasedata_call(daemon, 'state', values)['phase'] == 'missing'
    held = daemon.call('d.stop_close_claim_held', h)
    assert held == claim, (receipt, held)
    assert daemon.call('d.release_stop_close_claim', h, claim) == 1
    # Release publishes a durable terminal lease. The owning job must ack it
    # before a new independent operation can acquire this download.
    assert daemon.call('d.ack_stop_close_claim', h, job) == 1
    assert daemon.call('d.stop_close_claim_held', h) == ''
    daemon.call('d.stop', h)
    journal = daemon.session / '.rutorrent-stop-intents' / h
    assert journal.is_file()
    journal.chmod(0o644)
    expect_fault(lambda: erasedata_call(daemon, 'prepare', values), 'stop intent:')
    assert erasedata_call(daemon, 'state', values)['phase'] == 'missing'
    assert daemon.call('system.pid') > 0
    journal.chmod(0o600)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    journal.chmod(0o644)
    # Idempotence does not refresh the saved Stop token. An unknown current
    # token cannot consume an existing preparation or crash the RPC process.
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    expect_fault(lambda: erasedata_call(daemon, 'cancel', values), 'stop intent:')
    assert erasedata_call(daemon, 'state', values)['phase'] == 'prepared'
    assert daemon.call('system.pid') > 0
    journal.chmod(0o600)
    assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
    print('OBS exact preflight known refusal leaves no P; exact existing P remains idempotent', flush=True)


def erasedata_readd_revokes(daemon):
    h = daemon.fixture('erasedata-readd', start=False)
    (daemon.directory / 'dl' / 'erasedata-readd').write_bytes(b'newbytes')
    control = daemon.fixture('erasedata-unrelated', start=False)
    raw = (daemon.directory / 'erasedata-readd.torrent').read_bytes()
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    assert erasedata_call(daemon, 'state', values) == {'phase': 'prepared', 'live_relation': 'exact'}
    expect_fault(lambda: daemon.call('d.start', h), 'recovery held')
    wrong = (*values[:4], 'c' * 32, values[5])
    assert erasedata_call(daemon, 'state', wrong)['phase'] == 'mismatch'
    expect_fault(lambda: erasedata_call(daemon, 'erase', wrong), 'intent mismatch')
    assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
    assert erasedata_call(daemon, 'state', values)['phase'] == 'missing'
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    assert erasedata_call(daemon, 'erase', values) == 'committed'
    assert erasedata_call(daemon, 'state', values) == {'phase': 'committed', 'live_relation': 'absent'}
    expect_fault(lambda: erasedata_call(daemon, 'cancel', values), 'phase')
    # Successful re-add revokes C before any load-tail command. Ordinary Remove
    # entirely between collector ticks can never restore the original authority.
    daemon.call('load.raw', '', xmlrpc.client.Binary(raw))
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'readd after committed old erase')
    assert daemon.call('d.incarnation', h) != values[1]
    assert erasedata_call(daemon, 'state', values)['phase'] == 'missing'
    daemon.call('d.erase', h)
    expect_fault(lambda: erasedata_call(daemon, 'collect_start', values), 'missing intent')
    assert (daemon.directory / 'dl' / 'erasedata-readd').read_bytes() == b'newbytes'
    assert daemon.call('d.hash', control) == control
    assert (daemon.session / '.rutorrent-stop-intents' / (h + '.erasedata.lock')).exists()


def erasedata_prepared_restart(daemon):
    h = daemon.fixture('erasedata-prepared-restart', start=False)
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    with (daemon.directory / 'test.rc').open('a') as rc:
        rc.write('\nmethod.set_key=event.download.inserted,ed-generic,"d.custom1.set=generic"\n')
        rc.write('method.set_key=event.download.inserted_session,ed-session,"d.custom2.set=session"\n')
        rc.write('view.filter=main,"d.custom3.set=filter"\n')
        rc.write('view.event_added=main,"d.custom4.set=view"\n')
    daemon.stop(kill=True)
    daemon.start()
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'exact prepared original session restore')
    assert [daemon.call('d.custom' + str(n), h) for n in range(1, 5)] == ['', '', '', '']
    assert [h] in daemon.call('d.multicall2', '', 'main', 'd.hash='), 'held original remains visible'
    assert erasedata_call(daemon, 'state', values) == {'phase': 'prepared', 'live_relation': 'exact'}
    assert [daemon.call(method, h) for method in ('d.state', 'd.is_open', 'd.is_active')] == [0, 0, 0]
    assert h + '.erasedata' in daemon.call('d.message', h)
    expect_fault(lambda: daemon.call('d.start', h), 'recovery held')
    expect_fault(lambda: daemon.call('d.open', h), 'recovery held')
    assert erasedata_call(daemon, 'erase', values) == 'committed'


def erasedata_session_residue(daemon):
    h = daemon.fixture('erasedata-session-residue', start=False)
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    residue = daemon.session / (h + '.torrent.meta')
    residue.mkdir()
    expect_fault(lambda: erasedata_call(daemon, 'erase', values), '.torrent.meta')
    assert erasedata_call(daemon, 'state', values) == {'phase': 'erase-started', 'live_relation': 'absent'}
    assert erasedata_call(daemon, 'collect_start', values) == 'busy'
    residue.rmdir()  # Exact lab-created residue, manual repair under this test's authority.
    assert erasedata_call(daemon, 'erase', values) == 'committed'


def erasedata_actor(daemon, mode):
    # Native-owned PHP actor uses the same descriptor propagation as production.
    daemon.stop()
    script = daemon.directory / 'app/plugins/erasedata/collect_worker.php'
    script.parent.mkdir(parents=True)
    for path in [daemon.directory / 'app', script.parent.parent, script.parent]:
        path.chmod(0o755)
    script.write_text(r'''<?php
function callNative($name, $args) {
    $socket = stream_socket_client('unix:///data/rtorrent.sock', $errno, $error, 3);
    if (!$socket) throw new Exception('socket');
    $xml = '<?xml version="1.0"?><methodCall><methodName>system.erasedata.' . $name . '</methodName><params>';
    foreach (array_merge(array(''), $args) as $arg)
        $xml .= '<param><value><string>' . htmlspecialchars($arg, ENT_XML1) . '</string></value></param>';
    $xml .= '</params></methodCall>';
    $headers = "CONTENT_LENGTH\0" . strlen($xml) . "\0SCGI\0" . "1\0REQUEST_METHOD\0POST\0REQUEST_URI\0/RPC2\0";
    $request = strlen($headers) . ':' . $headers . ',' . $xml;
    while ($request !== '') { $n = fwrite($socket, $request); if (!$n) throw new Exception('write'); $request = substr($request, $n); }
    $answer = stream_get_contents($socket); fclose($socket);
    if (strpos($answer, '<fault>') !== false) throw new Exception($answer);
    return $answer;
}
$values = array($argv[2], $argv[3], $argv[4], $argv[1], $argv[5], $argv[6]);
$proof = array_merge($values, array((string)getmypid()));
$lease = fopen('php://fd/198', 'r+'); if (!$lease) exit(90);
try {
 callNative('collect_begin', $proof);
 file_put_contents('/data/actor-' . $argv[5], (string)getmypid());
 if (file_get_contents('/data/actor-mode') === 'family') {
  $helper = proc_open(array('/usr/bin/php85', '/data/lease-helper.php', $argv[5]),
      array(0 => array('file','/dev/null','r'), 1 => array('file','/dev/null','a'),
            2 => array('file','/dev/null','a'), 198 => $lease), $pipes);
  if (!is_resource($helper)) exit(91);
  while (!file_exists('/data/helper-' . $argv[5])) usleep(10000);
  callNative('collect_finish', $proof);
  file_put_contents('/data/finished-' . $argv[5], 'finished');
 }
 while (!file_exists('/data/release-' . $argv[5])) usleep(10000);
} catch (Throwable $e) { file_put_contents('/data/actor-error-' . $argv[5], $e->getMessage()); exit(92); }
''')
    script.chmod(0o644)
    (daemon.directory / 'actor-mode').write_text(mode)
    (daemon.directory / 'lease-helper.php').write_text(r'''<?php
$lease = fopen('php://fd/198', 'r+'); if (!$lease) exit(93);
file_put_contents('/data/helper-' . $argv[1], (string)getmypid());
posix_kill(getmypid(), SIGSTOP);
while (!file_exists('/data/helper-release-' . $argv[1])) usleep(10000);
''')
    daemon.environment = {'RUTORRENT_NATIVE_PHP': '/usr/bin/php85', 'RUTORRENT_NATIVE_APP_ROOT': '/data/app'}
    daemon.supervised = mode == 'family'
    daemon.start()


def erasedata_family_restart(daemon):
    erasedata_actor(daemon, 'family')
    h = daemon.fixture('erasedata-family', start=False)
    raw = (daemon.directory / 'erasedata-family.torrent').read_bytes()
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    assert erasedata_call(daemon, 'erase', values) == 'committed'
    expect_fault(lambda: erasedata_call(daemon, 'collect_begin', values, '1'), 'exact native worker')
    assert erasedata_call(daemon, 'collect_start', values) == 'spawned'
    finished = daemon.directory / ('finished-' + values[4])
    daemon.wait(lambda: finished.exists(), 'worker finish while helper is stopped')
    actor = int((daemon.directory / ('actor-' + values[4])).read_text())
    helper = int((daemon.directory / ('helper-' + values[4])).read_text())
    assert erasedata_call(daemon, 'state', values)['phase'] == 'missing'
    # Kill PHP while its stopped descendant retains the exact inherited OFD.
    docker('exec', daemon.name, 'kill', '-9', str(actor))
    before = (daemon.directory / 'native.log').read_text().count('collector-busy')
    daemon.call('load.raw', '', xmlrpc.client.Binary(raw))
    daemon.wait(lambda: (daemon.directory / 'native.log').read_text().count('collector-busy') > before,
                'helper excludes new load even after E retirement and PHP death')
    native = daemon.call('system.pid')
    docker('exec', daemon.name, 'kill', '-9', str(native))
    daemon.wait(lambda: docker('exec', daemon.name, 'test', '-d', '/proc/' + str(native), check=False).returncode != 0,
                'exact old daemon exit')
    daemon.socket.unlink(missing_ok=True)
    (daemon.session / 'rtorrent.lock').unlink(missing_ok=True)
    docker('exec', '-d', daemon.name, '/w/src/rtorrent', '-n', '-o', 'import=/data/test.rc')
    daemon.wait(lambda: daemon.call('system.pid') != native, 'cold native generation')
    before = (daemon.directory / 'native.log').read_text().count('collector-busy')
    daemon.call('load.raw', '', xmlrpc.client.Binary(raw))
    daemon.wait(lambda: (daemon.directory / 'native.log').read_text().count('collector-busy') > before,
                'cold generation observes surviving helper even when E is absent')
    (daemon.directory / ('helper-release-' + values[4])).write_text('release')
    docker('exec', daemon.name, 'kill', '-CONT', str(helper))
    lock = daemon.session / '.rutorrent-stop-intents' / (h + '.erasedata.lock')
    def released():
        import fcntl
        with lock.open('r+') as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
    daemon.wait(released, 'last helper lifetime release')
    daemon.call('load.raw', '', xmlrpc.client.Binary(raw))
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'successful retry after family exit')
    newer = erasedata_tuple(daemon, h, 'c' * 32)
    assert erasedata_call(daemon, 'prepare', newer) == 'prepared'
    expect_fault(lambda: erasedata_call(daemon, 'collect_finish', values, str(actor)), 'intent mismatch')
    assert erasedata_call(daemon, 'state', newer)['phase'] == 'prepared'


def erasedata_shared_pool(daemon):
    erasedata_actor(daemon, 'hold')
    values = []
    for index in range(9):
        h = daemon.fixture('erasedata-pool-' + str(index), start=False)
        row = erasedata_tuple(daemon, h, format(index + 1, '032x'), 'pooluser' + str(index % 2))
        assert erasedata_call(daemon, 'prepare', row) == 'prepared'
        assert erasedata_call(daemon, 'erase', row) == 'committed'
        values.append(row)
    for row in values[:8]:
        assert erasedata_call(daemon, 'collect_start', row) == 'spawned'
    for row in values[:8]:
        daemon.wait(lambda row=row: (daemon.directory / ('actor-' + row[4])).exists(), 'exact native actor admission')
    assert erasedata_call(daemon, 'collect_start', values[8]) == 'full'
    assert len(list(daemon.directory.glob('actor-*'))) == 9  # Includes actor-mode.
    for row in values[:8]:
        (daemon.directory / ('release-' + row[4])).write_text('release')
    daemon.wait(lambda: erasedata_call(daemon, 'collect_start', values[8]) == 'spawned', 'reaped reservation permits ninth actor')
    (daemon.directory / ('release-' + values[8][4])).write_text('release')


def erasedata_uncertain_erase(daemon):
    h = daemon.fixture('erasedata-uncertain', start=False)
    values = erasedata_tuple(daemon, h)
    try:
        result = erasedata_call(daemon, 'prepare', values)
        assert result == 'prepared'
        erasedata_call(daemon, 'erase', values)
    except (OSError, RuntimeError):
        pass
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                'exact erasedata crash cut')
    assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '137'
    before = (daemon.session / '.rutorrent-stop-intents' / (h + '.erasedata')).read_bytes()
    assert before[3:4] == (b'P' if daemon.cut == 'erasedata-after-prepare' else b'E')
    docker('rm', daemon.name)
    daemon.cut = ''
    daemon.start()
    state = erasedata_call(daemon, 'state', values)
    if state['live_relation'] == 'exact':
        assert daemon.call('d.state', h) == 0 and not daemon.call('d.is_open', h)
    assert erasedata_call(daemon, 'erase', values) == 'committed'
    assert erasedata_call(daemon, 'state', values) == {'phase': 'committed', 'live_relation': 'absent'}


def erasedata_unproven_session(daemon):
    for index, phase in enumerate(('P', 'E', 'C')):
        h = daemon.fixture('erasedata-unproven-' + phase, start=False)
        values = erasedata_tuple(daemon, h, format(index + 1, '032x'))
        assert erasedata_call(daemon, 'prepare', values) == 'prepared'
        saved = {p.name: p.read_bytes() for p in daemon.session.glob(h + '.torrent*') if p.is_file()}
        metadata = h + '.torrent.rtorrent'
        token = b'11:incarnation32:' + values[1].encode()
        assert saved[metadata].count(token) == 1
        if phase == 'C': assert erasedata_call(daemon, 'erase', values) == 'committed'
        daemon.stop(kill=True)
        record = daemon.session / '.rutorrent-stop-intents' / (h + '.erasedata')
        if phase == 'E': record.write_bytes(record.read_bytes().replace(b'e1:P:', b'e1:E:', 1))
        exact = record.read_bytes()
        for replacement in (b'', b'11:incarnation32:' + b'z' * 32):
            for name, raw in saved.items():
                (daemon.session / name).write_bytes(raw.replace(token, replacement) if name == metadata else raw)
                (daemon.session / name).chmod(0o600)
            daemon.start()
            daemon.wait(lambda: 'unproven session identity refused' in (daemon.directory / 'native.log').read_text(),
                        'unknown saved identity cannot revoke ' + phase)
            assert record.read_bytes() == exact
            expect_fault(lambda: daemon.call('d.hash', h), 'info-hash not found')
            assert erasedata_call(daemon, 'state', values)['live_relation'] == 'absent'
            daemon.stop(kill=True)
        for name, raw in saved.items():
            (daemon.session / name).write_bytes(raw)
            (daemon.session / name).chmod(0o600)
        daemon.start()
        if phase == 'C':
            daemon.wait(lambda: 'erased session refused' in (daemon.directory / 'native.log').read_text(),
                        'committed original session cannot resurrect')
            assert record.read_bytes() == exact
        else:
            daemon.wait(lambda: daemon.call('d.hash', h) == h, 'exact original session remains recoverable')
            assert not daemon.call('d.is_active', h)
            assert erasedata_call(daemon, 'erase', values) == 'committed'


def move_outcome_acknowledgement(daemon):
    # A retired cancellation is visible until the user acknowledges it. This
    # must never acknowledge a retained unsafe/terminal queue obligation.
    h, q = move_complete(daemon, 'move-outcome-ack')
    receipt = daemon.call('d.stop_close_claim', h, 'e' * 32)
    assert daemon.call('system.autotools.move_state', '', h) == 'none'
    assert 'superseded-by-user' in daemon.call('d.message', h)
    daemon.call('d.release_stop_close_claim', h, receipt.split('|')[0])
    daemon.call('session.save')
    daemon.stop()
    daemon.start()
    assert 'superseded-by-user' in daemon.call('d.message', h), 'unacknowledged cancellation lost on restart'
    daemon.call('d.message.set', h, '')
    assert daemon.call('d.message', h) == '', 'retired Move cancellation overrides explicit user acknowledgement'
    assert daemon.call('d.custom', h, 'autotools-native-outcome') == ''
    assert daemon.call('system.autotools.move_state', '', h) == 'none'
    daemon.call('d.message.set', h, 'independent user message')
    assert daemon.call('d.message', h) == 'independent user message'
    daemon.call('session.save')
    daemon.stop()
    daemon.start()
    assert daemon.call('d.custom', h, 'autotools-native-outcome') == '', 'acknowledged outcome returned after restart'
    # Expiry is the other retired native outcome and has the same explicit
    # acknowledgement contract, without launching a worker.
    expired, expired_q = move_complete(daemon, 'move-outcome-expired')
    expired_record = daemon.session / '.rutorrent-stop-intents' / (expired + '.move')
    fields = expired_record.read_text().rstrip('\n').split(':')
    fields[4] = str(int(time.time()) - 86401)
    expired_record.write_text(':'.join(fields) + '\n')
    assert daemon.call('system.autotools.move_dispatch', '', 'moveuser') == 'idle'
    assert not expired_record.exists()
    assert 'expired' in daemon.call('d.message', expired)
    for message in ('independent user message', 'autotools: move refused: synthetic plugin notice',
                    'datadir: move refused: synthetic plugin notice', 'autotools: move cancelled: expired prefix'):
        daemon.call('d.message.set', expired, message)
        assert daemon.call('d.custom', expired, 'autotools-native-outcome') == 'expired', 'nonempty plugin message acknowledged native outcome'
        assert daemon.call('d.message', expired) == message
    daemon.call('d.message.set', expired, '')
    assert daemon.call('d.custom', expired, 'autotools-native-outcome') == ''
    daemon.call('d.message.set', expired, 'independent user message')
    assert daemon.call('d.message', expired) == 'independent user message'
    daemon.call('d.message.set', expired, '')
    assert daemon.call('d.message', expired) == ''
    # A stale outcome must not make a retained malformed Q dismissible.
    h, q = move_complete(daemon, 'move-outcome-retained')
    record = daemon.session / '.rutorrent-stop-intents' / (h + '.move')
    before = record.read_bytes()
    daemon.call('d.custom.set', h, 'autotools-native-outcome', 'expired')
    record.chmod(0o644)
    daemon.call('d.message.set', h, '')
    assert daemon.call('d.custom', h, 'autotools-native-outcome') == 'expired'
    assert record.read_bytes() == before and record.stat().st_mode & 0o7777 == 0o644
    record.chmod(0o600)


def move_dispatch_record_isolation(daemon):
    user = 'moveuser'
    dispatcher_actor(daemon, user)
    scripts = daemon.directory / 'app' / 'plugins' / 'autotools'
    scripts.mkdir(mode=0o755)
    (scripts / 'move_worker.php').write_text('<?php\n')
    (scripts / 'move_worker.php').chmod(0o644)
    (bad, bad_q), (healthy, healthy_q) = sorted(
        move_complete(daemon, 'move-record-isolation-' + str(n), user) for n in range(2))
    # Capture the bad Q first; unreadability cannot retire its Stop obligation.
    claim = daemon.call('d.autotools.move_begin', bad, bad_q, daemon.call('d.incarnation', bad))
    assert claim.startswith('active|'), claim
    intent = daemon.session / '.rutorrent-stop-intents'
    record, lease = intent / (bad + '.move'), intent / (bad + '.claim')
    before, held = record.read_bytes(), lease.read_bytes()
    record.chmod(0o644)
    dispatch = lambda: daemon.call('system.autotools.move_dispatch', '', user)
    try:
        assert dispatch() == 'spawned', 'unreadable first record starved healthy later Move'
        actors = daemon.directory / 'actor.log'
        daemon.wait(lambda: actors.exists() and healthy in actors.read_text(), 'healthy Move actor after corrupt record')
        assert bad not in actors.read_text(), 'unsafe Move record launched a worker'
        assert daemon.call('system.autotools.move_state', '', healthy).startswith('queued:')
        assert dispatch() == 'held', 'only held work must stay classified as held'
        daemon.call('d.message.set', bad, '')
        assert 'held:' in daemon.call('d.message', bad)
        assert record.read_bytes() == before and lease.read_bytes() == held, 'unsafe Q or captured lease changed'
        assert daemon.call('d.stop_close_claim_held', bad) == claim.split('|')[1]
    finally:
        record.chmod(0o600)


def move_finished_hook_refusal(daemon):
    # This is the core grammar used by AutoTools' registered finished hook.
    # Application registration is independently pinned in MoveAdmissionTest.
    h, q = move_complete(daemon, 'move-finished-hook-refusal')
    daemon.call('d.autotools.move_finish', h, q)
    record = daemon.session / '.rutorrent-stop-intents' / (h + '.move')
    record.mkdir(mode=0o700)
    daemon.call('method.set_key', '', 'event.download.finished', 'automove',
                'try="d.autotools.move_enqueue=moveuser"')
    daemon.call('method.set_key', '', 'event.download.finished', 'zz-native-later',
                'd.custom.set=finished-later,ran')
    expect_fault(lambda: daemon.call('d.autotools.move_enqueue', h, 'moveuser'), 'record-unreadable')
    assert daemon.call('event.download.finished', h) == 0
    assert daemon.call('d.custom', h, 'finished-later') == 'ran', 'enqueue refusal skipped later finished hook'
    assert 'record-unreadable' in daemon.call('d.message', h)
    assert record.is_dir(), 'hook refusal changed unknown record'


def move_pool(daemon):
    user = 'moveuser'
    digest = dispatcher_actor(daemon, user)
    scripts = daemon.directory / 'app' / 'plugins' / 'autotools'
    scripts.mkdir(mode=0o755)
    (scripts / 'move_worker.php').write_text('<?php\n')
    (scripts / 'move_worker.php').chmod(0o644)
    jobs = [move_complete(daemon, 'pool-move-' + str(n), user) for n in range(3)]
    dispatch = lambda: daemon.call('system.autotools.move_dispatch', '', user)
    assert dispatch() == 'spawned'
    assert dispatch() == 'spawned'
    assert dispatch() == 'full', 'Move exceeded its two shared reservations'
    # Six retracker workers can use the remaining slots; the seventh cannot.
    for n in range(7):
        h = daemon.fixture('pool-rr-' + str(n), start=False)
        marker = daemon.call('d.retrackers.enqueue_original', h, daemon.call('d.local_id', h), digest, '0')
        result = daemon.call('system.retrackers.worker_start', '', h, marker.rsplit(':', 1)[1], daemon.call('d.incarnation', h), user)
        assert result == ('spawned' if n < 6 else 'full'), result
    actors = daemon.directory / 'actor.log'
    daemon.wait(lambda: len([line for line in actors.read_text().splitlines() if '/move_worker.php ' in line]) == 2,
                'two fixed Move actors')
    lines = [line for line in actors.read_text().splitlines() if '/move_worker.php ' in line]
    line = lines[0].split()
    h, q = line[2], line[3]
    pid = line[-1].split('=')[1]
    record = daemon.session / '.rutorrent-stop-intents' / (h + '.move')
    docker('exec', daemon.name, 'kill', '-9', pid)
    daemon.wait(lambda: b':1:' in record.read_bytes() and b':worker-exit' in record.read_bytes(), 'counted Move exit')
    state = daemon.call('system.autotools.move_state', '', h)
    assert state.endswith(':worker-exit'), state
    assert f'r1:{q}:1:' in state
    assert dispatch() == 'spawned', 'reaped shared reservation did not become available'



def move_worker_exhaustion(daemon):
    user = 'moveuser'
    dispatcher_actor(daemon, user)
    scripts = daemon.directory / 'app' / 'plugins' / 'autotools'
    scripts.mkdir(mode=0o755)
    (scripts / 'move_worker.php').write_text('<?php\n')
    (scripts / 'move_worker.php').chmod(0o644)
    h, q = move_complete(daemon, 'move-exhausted', user)
    i = daemon.call('d.incarnation', h)
    receipt = daemon.call('d.autotools.move_begin', h, q, i)
    assert receipt.startswith('active|')
    token = receipt.split('|')[1]
    record = daemon.session / '.rutorrent-stop-intents' / (h + '.move')
    actors = daemon.directory / 'actor.log'
    dispatch = lambda: daemon.call('system.autotools.move_dispatch', '', user)
    for count in range(1, 7):
        if count > 1:
            fields = record.read_text().strip().split(':')
            fields[8] = '1'  # Advance only the fixture's clock eligibility; keep Q/count/reason.
            record.write_text(':'.join(fields) + '\n')
        before = actors.read_text().splitlines() if actors.exists() else []
        assert dispatch() == 'spawned'
        daemon.wait(lambda: len(actors.read_text().splitlines()) > len(before), 'Move actor launch')
        pid = actors.read_text().splitlines()[-1].split(' pid=')[1]
        docker('exec', daemon.name, 'kill', '-9', pid)
        assert dispatch() == 'idle', 'reaped identity relaunched before exit accounting/backoff'
        daemon.wait(lambda: len(record.read_text().strip().split(':')) == 10 and
                    record.read_text().strip().split(':')[7] == str(count), 'Move worker exit counted')
        fields = record.read_text().strip().split(':')
        assert fields[9] == 'worker-exit'
        due = int(fields[8])
        assert due == 0 if count == 6 else 0 < due - int(time.time()) <= 60 * 2 ** (count - 1)
        assert daemon.call('d.stop_close_claim_held', h) == token, 'exit retired captured lease'
    assert daemon.call('system.autotools.move_state', '', h) == 'held:worker-exit'
    assert daemon.call('system.autotools.move_owner', '', h) == hashlib.sha256(user.encode()).hexdigest()
    assert dispatch() == 'idle'
    assert 'retries exhausted' in daemon.call('d.message', h)
    assert daemon.call('system.autotools.move_reset', '', h) == 'reset'
    assert daemon.call('d.stop_close_claim_held', h) == token
    assert dispatch() == 'spawned', 'reset did not resume the retained recovery'


def move_capture_restart(daemon):
    name = 'move-capture-restart'
    h, q = move_complete(daemon, name)
    record = daemon.session / '.rutorrent-stop-intents' / (h + '.move')
    saved = record.read_bytes()
    job = same_hash_job(daemon, name, worker=False)
    assert record.read_bytes() == saved, 'capture erase lost native Move intent'
    daemon.stop(kill=True)
    daemon.start()
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'captured original restored')
    assert record.read_bytes() == saved
    assert daemon.call('d.custom', h, 'retrackers-queued') == job['queue']
    assert daemon.call('d.custom', h, 'retrackers-queue-finished') == ''
    assert daemon.call('system.autotools.move_state', '', h).startswith('queued:')


def move_storage(daemon):
    # A failed record publication must be visible after the volatile message
    # is cleared, without terminating an event hook or touching payload.
    h, q = move_complete(daemon, 'move-storage')
    assert daemon.call('d.autotools.move_finish', h, q) == 'finished'
    intent = daemon.session / '.rutorrent-stop-intents'
    intent.chmod(0o500)
    try:
        expect_fault(lambda: daemon.call('d.autotools.move_enqueue', h, 'moveuser'), 'record-unreadable')
        daemon.call('d.message.set', h, '')
        assert 'record-malformed' in daemon.call('d.message', h)
        assert daemon.call('system.pid') > 0
    finally:
        intent.chmod(0o700)
    assert daemon.call('d.autotools.move_enqueue', h, 'moveuser').startswith('queued:')
    assert daemon.call('d.message', h) == ''
    intent.chmod(0o500)
    try:
        expect_fault(lambda: daemon.call('d.autotools.move_enqueue', h, 'moveuser'), 'record-unreadable')
    finally:
        intent.chmod(0o700)
    assert daemon.call('d.autotools.move_enqueue', h, 'moveuser').startswith('exists:')
    assert daemon.call('d.message', h) == '', 'repaired idempotent enqueue retained owned refusal'



def move_foreign_leaf(daemon):
    # Another Unix UID writes the leaf while the owner has temporarily made
    # its parents writable. Restoring parent permissions does not make that
    # foreign single-link regular record admissible.
    h, q = move_complete(daemon, 'move-foreign-leaf')
    other = daemon.fixture('move-foreign-control', start=False)
    intent = daemon.session / '.rutorrent-stop-intents'
    record = intent / (h + '.move')
    original = record.read_bytes()
    record.unlink()
    daemon.session.chmod(0o777)
    intent.chmod(0o777)
    try:
        docker('exec', '--user', '65534:65534', daemon.name, 'sh', '-c',
               'umask 077; printf %s "$1" > "$2"', 'sh', original.decode(),
               '/data/.session/.rutorrent-stop-intents/' + h + '.move')
    finally:
        intent.chmod(0o700)
        daemon.session.chmod(0o2700)
    assert record.stat().st_uid == 65534
    assert daemon.call('system.autotools.move_state', '', h) == 'held:record-malformed'
    expect_fault(lambda: daemon.call('d.autotools.move_begin', h, q, daemon.call('d.incarnation', h)), 'record-unreadable')
    assert daemon.call('d.hash', other) == other
    assert daemon.call('system.pid') > 0
    record.unlink()
    record.write_bytes(original)
    record.chmod(0o600)
    assert daemon.call('d.autotools.move_cancel', h, q, 'configuration-declined') == 'cancelled'


def move_corrupt(daemon):
    hash_, q = move_complete(daemon, 'move-corrupt')
    record = daemon.session / '.rutorrent-stop-intents' / (hash_ + '.move')
    original = record.read_bytes()
    record.write_bytes(b'm1:broken\n')
    assert daemon.call('system.autotools.move_state', '', hash_) == 'held:record-malformed'
    daemon.call('d.message.set', hash_, '')
    assert str(hash_) + '.move' in daemon.call('d.message', hash_)
    expect_fault(lambda: daemon.call('d.erase', hash_), 'Move record blocks')
    assert daemon.call('system.pid') > 0
    record.write_bytes(original)
    assert daemon.call('d.autotools.move_cancel', hash_, q, 'configuration-declined') == 'cancelled'


def samehash_prepared_prior(daemon, foreign=False):
    # ACC4-OWN-N-01: a previous ordinary owner pointer belongs to the source,
    # while prepared belongs to its committed same-hash successor.
    daemon.stop(kill=True)
    daemon.cut = ''
    daemon.start()
    unrelated = daemon.fixture('prepared-unrelated', start=False)
    daemon.call('d.save_full_session', unrelated)
    daemon.wait(lambda: (daemon.session / (unrelated + '.torrent')).exists(), 'unrelated session save')
    name = 'prepared-prior'
    (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    hash_ = daemon.fixture(name)
    daemon.wait(lambda: daemon.call('d.is_hash_checked', hash_) == 1, 'initial hash check')
    tx, incarnation = daemon.begin(hash_)
    assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
    pointer = daemon.session / '.retrackers-migration' / (hash_ + '.owner.current')
    daemon.stop(kill=True)
    daemon.cut = 'after-samehash-prepared'
    daemon.start()
    job = same_hash_job(daemon, name, worker=False)
    candidate = load_candidate(daemon, job)
    assert candidate != incarnation
    assert daemon.call('d.retrackers.commit', hash_, hash_, job['local'], job['tx']) == 'committed'
    try:
        daemon.call('d.retrackers.release_committed', hash_, job['tx'], candidate)
    except (OSError, RuntimeError):
        pass
    else:
        raise AssertionError('samehash prepare cut did not end the daemon')
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false', 'prepare cut exit')
    assert pointer.read_text().strip().split(':')[-1] == incarnation, 'cut must retain source owner incarnation'
    assert pointer.read_text().strip().split(':')[-1] != candidate
    assert (daemon.session / '.retrackers-migration' / (hash_ + '.prepared.receipt')).exists()
    docker('rm', daemon.name)
    if foreign:
        pointer.write_text('retired:' + hash_ + ':' + 'f' * 32 + '\n')
    daemon.cut = ''
    daemon.start()
    assert daemon.call('d.hash', unrelated) == unrelated
    if foreign:
        assert hash_ not in [row[0] for row in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
        assert 'RR prepared startup authority mismatch' in (daemon.directory / 'native.log').read_text()
        assert (daemon.directory / 'dl' / name).read_bytes() == b'xxxxxxxx'
        return
    daemon.wait(lambda: daemon.call('d.hash', hash_) == hash_, 'samehash prepared source returns')
    assert daemon.call('system.retrackers.original_claim', '', hash_).startswith('finalized:' + job['tx'] + ':')
    assert daemon.call('d.incarnation', hash_) == candidate
    assert (daemon.directory / 'dl' / name).read_bytes() == b'xxxxxxxx'
    assert daemon.call('d.custom', hash_, 'retrackers-queued') == job['queue']
    assert daemon.call('d.custom', hash_, 'retrackers-queue-finished').endswith(job['queue'][68:])
    daemon.stop(kill=True)
    daemon.start()
    assert daemon.call('d.hash', hash_) == hash_



def full_hash_passes(daemon, h):
    # libtorrent logs each full hash pass with try_quick:0.
    lines = (daemon.directory / 'native.log').read_text().splitlines()
    return len([line for line in lines if h in line and 'try_quick:0.' in line])


def samehash_resume(daemon):
    # ACC4-SCALE-01 / ACC4-OWN-P4c: copying the captured resume proof must
    # keep active, paused and multi-file replacements on its normal
    # quick-check path (sizes/mtimes still apply).
    # A candidate carrying its own resume loses it to the plain load; apply
    # restores the captured one, so no line says the progress was dropped.
    for paused, multi, carried in ((False, False, False), (True, False, False), (False, True, False),
                                   (False, False, True)):
        job = same_hash_job(daemon, 'resume-paused-%d-%d-%d' % (paused, multi, carried), paused=paused,
                            worker=False, multi=multi, carried=carried)
        h = job['hash']
        initial = full_hash_passes(daemon, h)
        assert initial == 1, ('initial full hash passes', initial)
        candidate = load_candidate(daemon, job)
        log = (daemon.directory / 'native.log').read_text()
        assert 'RR apply resume not inherited: ' + h not in log, log[-2000:]
        assert 'Resume progress not trusted: ' + h not in log, log[-2000:]
        assert daemon.call('d.retrackers.commit', h, h, job['local'], job['tx']) == 'committed'
        assert daemon.call('d.retrackers.release_committed', h, job['tx'], candidate) == 'released'
        if paused:
            assert daemon.call('d.complete', h) == 1, 'paused completion bit lost'
            daemon.call('d.start', h)
        daemon.wait(lambda: daemon.call('d.is_active', h) == 1 and daemon.call('d.is_hash_checked', h) == 1,
                    'samehash replacement resumed')
        assert full_hash_passes(daemon, h) == initial, 'samehash replacement hashed payload twice'
        assert job['payload'].read_bytes() == b'xxxxxxxx'


def samehash_resume_elsewhere(daemon):
    # A candidate at another root when apply runs inherits no captured
    # progress: apply says so, and the start hashes the data at the source's
    # root that a later creation command restored.
    job = same_hash_job(daemon, 'resume-elsewhere', worker=False)
    h = job['hash']
    candidate = load_candidate(daemon, job, root='/data/dl/elsewhere')
    log = (daemon.directory / 'native.log').read_text()
    assert 'RR apply resume not inherited: ' + h + ': ' in log, log[-2000:]
    assert daemon.call('d.retrackers.commit', h, h, job['local'], job['tx']) == 'committed'
    assert daemon.call('d.retrackers.release_committed', h, job['tx'], candidate) == 'released'
    daemon.wait(lambda: daemon.call('d.complete', h) == 1 and daemon.call('d.is_active', h) == 1,
                'replacement hashed and resumed')
    assert full_hash_passes(daemon, h) == 2, 'the replacement kept progress it was not given'


def pause_kept(daemon):
    # A paused (open, inactive) original stays paused through a completed
    # same-hash transaction: the release reopens what capture closed.
    job = same_hash_job(daemon, 'pause-kept', paused=True, worker=False)
    incarnation = load_candidate(daemon, job)
    assert daemon.call('d.retrackers.commit', job['hash'], job['hash'], job['local'], job['tx']) == 'committed'
    assert daemon.call('d.retrackers.release_committed', job['hash'], job['tx'], incarnation) == 'released'
    owner_restored(daemon, job, completed=True)


def release_erased_owner(daemon):
    # No original claim protects a committed v1 owner, so a handler of the
    # release's own start may erase it: the release refuses, the daemon lives.
    name = 'release-erased'
    (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    h = daemon.fixture(name)
    daemon.wait(lambda: daemon.call('d.complete', h) == 1 and daemon.call('d.is_hash_checked', h) == 1,
                'source hash check complete')
    daemon.call('d.stop', h)
    daemon.call('d.close', h)
    local = daemon.call('d.local_id', h)
    marker = 'v1:original:1:' + local + ':' + 'c' * 64
    for key in ('retrackers-recovery', 'retrackers-recovery-ack'):
        daemon.call('d.custom.set', h, key, marker)
    raw = encode({'announce': 'http://retracker.invalid/announce', 'info': fixture_info(name)})
    (daemon.directory / ('candidate-' + name + '.torrent')).write_bytes(raw)
    tx = 'd' * 32
    daemon.call('d.retrackers.capture_erase', h, local, marker, h, tx, hashlib.sha256(raw).hexdigest())
    daemon.call('load.normal', '', '/data/candidate-' + name + '.torrent',
                'd.custom.set=retrackers-recovery,v1:candidate-claim:' + tx,
                'd.retrackers.apply=' + h + ',' + local + ',' + tx,
                'd.custom.set=retrackers-recovery,v1:candidate-ready:' + tx,
                'd.custom.set=retrackers-recovery-ack,v1:candidate-ready:' + tx)
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'candidate load')
    candidate = daemon.call('d.incarnation', h)
    assert daemon.call('d.retrackers.commit', h, h, local, tx) == 'committed'
    daemon.call('method.set_key', '', 'event.download.hash_queued', 'release_erase', 'd.erase=')
    expect_fault(lambda: daemon.call('d.retrackers.release_committed', h, tx, candidate), 'RR release owner was erased during its start.')
    daemon.call('method.set_key', '', 'event.download.hash_queued', 'release_erase')
    assert h not in [row[0] for row in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
    daemon.stop()


def erase_retire_batch(daemon):
    # Erases queue their tombstones for one batch a few seconds later instead
    # of three directory syncs each. A clean shutdown runs a pending batch; a
    # crash before it leaves the tombstone to startup without resurrecting
    # anything.
    journal = daemon.session / '.retrackers-migration'
    hashes = []
    for index in range(7):
        hash_ = daemon.fixture('retire-batch-' + str(index))
        tx, incarnation = daemon.begin(hash_)
        assert daemon.call('d.retrackers.finish_original', hash_, tx, incarnation) == 'finalized'
        hashes.append(hash_)
    owned = lambda hash_: sorted(x.name[41:] for x in journal.iterdir() if x.name.startswith(hash_))
    for hash_ in hashes[:5]:
        daemon.call('d.erase', hash_)
    assert all(owned(h) == ['finalized.receipt', 'owner.current'] for h in hashes[:5]), 'not deferred'
    daemon.wait(lambda: not any(owned(h) for h in hashes[:5]), 'one deferred retirement batch', timeout=10)
    erased = time.time()
    daemon.call('d.erase', hashes[5])
    assert owned(hashes[5]) == ['finalized.receipt', 'owner.current'], 'not deferred'
    result = docker('stop', '-t', '60', daemon.name)
    state = docker('inspect', '-f', '{{.State.ExitCode}} {{.State.FinishedAt}}', daemon.name).stdout.split()
    docker('rm', daemon.name)
    assert state[0] == '0', (state, result)
    # The batch timer waits at least two seconds from the main loop's cached
    # time at the erase, so an exit well within them proves that the shutdown
    # itself retired the tombstone.
    stamp = re.fullmatch(r'(\S+?)(?:\.(\d+))?Z', state[1])
    finished = datetime.datetime.strptime(stamp.group(1), '%Y-%m-%dT%H:%M:%S').replace(
        tzinfo=datetime.timezone.utc).timestamp() + float('0.' + (stamp.group(2) or '0'))
    print(f'  clean exit {finished - erased:.2f} s after the erase', flush=True)
    assert finished - erased < 1.9, f'the daemon took {finished - erased:.2f} s to exit after the erase'
    assert not owned(hashes[5]), 'clean shutdown kept the pending tombstone: ' + repr(owned(hashes[5]))
    daemon.start()
    daemon.call('d.erase', hashes[6])
    daemon.stop(kill=True)
    assert owned(hashes[6]) == ['finalized.receipt', 'owner.current']
    daemon.start()
    assert not daemon.call('d.multicall2', '', 'main', 'd.hash='), 'erased owner resurrected'
    assert not owned(hashes[6]), 'startup kept the pending tombstone: ' + repr(owned(hashes[6]))


def dispatcher_actor(daemon, user):
    # The fake php85 actor and a single-user ledger profile, as dispatcher_gate.
    compile_fixture(daemon, 'fake-php.cc', 'fake-php')
    scripts = daemon.directory / 'app' / 'plugins' / 'retrackers'
    scripts.mkdir(parents=True)
    for path in (daemon.directory, daemon.directory / 'app', scripts.parent, scripts):
        path.chmod(0o755)
    for script in ('dispatch.php', 'update.php'):
        (scripts / script).write_text('<?php\n')
        (scripts / script).chmod(0o644)
    (daemon.directory / 'fake-php').chmod(0o755)
    daemon.stop()
    daemon.environment = {'RUTORRENT_NATIVE_PHP': '/data/fake-php', 'RUTORRENT_NATIVE_APP_ROOT': '/data/app'}
    daemon.start()
    digest = hashlib.sha256(user.encode()).hexdigest()
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    daemon.call('method.set_key', '', 'rr.receipts.v1', 'pv:' + 'a' * 32, '1')
    daemon.call('method.set_key', '', 'rr.receipts.v1', 'pf:' + digest + ':' + 'b' * 64, '1')
    return digest


def dispatcher_gate_busy(daemon):
    # Work that a pass cannot do now launches nothing: a none claim under a
    # file-operation stop lease, and worker jobs while all eight slots run.
    # Dequeueing a finalized claim needs no slot and still launches.
    user = 'busyuser'
    digest = dispatcher_actor(daemon, user)
    dispatch = lambda: daemon.call('system.retrackers.dispatcher_start', '', user)
    leased = daemon.fixture('busy-lease', start=False)
    queue = uuid.uuid4().hex
    daemon.call('d.custom.set', leased, 'retrackers-queued', 'q1:' + digest + ':' + queue)
    daemon.call('d.stop_close_claim', leased, 'b' * 32)
    expect_fault(lambda: daemon.call('d.retrackers.enqueue_original', leased, daemon.call('d.local_id', leased),
                                    digest, '0'), 'reserved for a file operation')
    assert dispatch() == 'idle', 'pass launched while a stop lease refuses enqueue'
    jobs = []
    for index in range(9):
        hash_ = daemon.fixture('busy-' + str(index), start=False)
        marker = daemon.call('d.retrackers.enqueue_original', hash_, daemon.call('d.local_id', hash_), digest, '0')
        jobs.append((hash_, marker.rsplit(':', 1)[1], daemon.call('d.incarnation', hash_)))
    for hash_, tx, incarnation in jobs[:8]:
        assert daemon.call('system.retrackers.worker_start', '', hash_, tx, incarnation, user) == 'spawned'
    hash_, tx, incarnation = jobs[8]
    assert daemon.call('system.retrackers.worker_start', '', hash_, tx, incarnation, user) == 'full'
    assert dispatch() == 'idle', 'pass launched while every worker slot is busy'
    done = daemon.fixture('busy-done', start=False)
    marker = daemon.call('d.retrackers.enqueue_original', done, daemon.call('d.local_id', done), digest, '0')
    assert daemon.call('d.retrackers.finish_original', done, marker.rsplit(':', 1)[1],
                       daemon.call('d.incarnation', done)) == 'finalized'
    assert dispatch() == 'spawned', 'finalized claim was not dispatched with a full pool'


def dispatcher_gate_cost(daemon):
    # Waiting and terminal jobs without a completion marker are skipped before
    # any journal read: an unreadable claim of a waiting job does not count,
    # and two thousand waiting jobs keep the per-tick gate cheap.
    user = 'costuser'
    digest = hashlib.sha256(user.encode()).hexdigest()
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    daemon.call('method.set_key', '', 'rr.receipts.v1', 'pv:' + 'a' * 32, '1')
    daemon.call('method.set_key', '', 'rr.receipts.v1', 'pf:' + digest + ':' + 'b' * 64, '1')
    hashes = []
    for index in range(2000):
        info = {'length': 8, 'name': 'cost-' + str(index), 'piece length': 16384,
                'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
        hashes.append(hashlib.sha1(encode(info)).hexdigest().upper())
        daemon.call('load.raw', '', xmlrpc.client.Binary(encode({'info': info})))
    daemon.wait(lambda: len(daemon.call('d.multicall2', '', 'main', 'd.hash=')) == len(hashes),
                'two thousand loads', timeout=120)
    due = int(time.time()) + 3600
    calls = []
    for index, hash_ in enumerate(hashes):
        queue = uuid.uuid4().hex
        retry = (f'r1:{queue}:1:{due}:transport-unavailable' if index % 2 else
                 f'r1:{queue}:6:0:capture-refused')
        calls += [{'methodName': 'd.custom.set', 'params': [hash_, 'retrackers-queued', 'q1:' + digest + ':' + queue]},
                  {'methodName': 'd.custom.set', 'params': [hash_, 'retrackers-retry', retry]}]
    for offset in range(0, len(calls), 400):
        daemon.call('system.multicall', calls[offset:offset + 400])
    unreadable = daemon.session / '.retrackers-migration' / (hashes[1] + '.preclaim.receipt')
    unreadable.write_text('preclaim:malformed\n')
    unreadable.chmod(0o600)
    assert daemon.call('system.retrackers.dispatcher_start', '', user) == 'idle'
    samples = []
    for _ in range(15):
        began = time.perf_counter()
        assert daemon.call('system.retrackers.dispatcher_start', '', user) == 'idle'
        samples.append(time.perf_counter() - began)
    median = sorted(samples)[len(samples) // 2]
    print(f'  dispatcher_start with 2000 waiting or terminal jobs: median {median * 1000:.1f} ms', flush=True)
    assert median < 0.02, f'gate costs {median * 1000:.1f} ms per tick'


def defer_storage_failure(daemon):
    # A storage failure before the durable release receipt leaves the exact
    # expected retry, status and claim, so the same CAS succeeds after repair.
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    hash_ = daemon.fixture('defer-storage-failure', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    journal = daemon.session / '.retrackers-migration'
    prefix = hash_ + '.claim.' + tx
    receipt = journal / (prefix + '.late.receipt')
    sequence = int(receipt.read_text().split(':')[4]) + 1 if receipt.exists() else 1
    blocker = journal / (prefix + '.late.' + str(sequence) + '.a.torrent')
    blocker.mkdir(mode=0o700)
    prior = f'r1:{queue}:5:{int(time.time()) + 60}:capture-refused'
    daemon.call('d.custom.set', hash_, 'retrackers-retry', prior)
    terminal = f'r1:{queue}:6:0:capture-refused'
    defer = lambda: daemon.call('d.retrackers.defer_original', hash_, tx, incarnation, queue,
                                prior, terminal)
    expect_fault(defer, 'failed to rename torrent file')
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == prior, 'retry advanced without release'
    assert daemon.call('d.message', hash_) == '', 'exhaustion shown without release'
    assert daemon.call('d.custom', hash_, 'retrackers-recovery') == marker
    assert daemon.call('system.retrackers.original_claim', '', hash_).startswith('original:' + tx + ':')
    assert 'wp:' + local in daemon.call('method.list_keys', '', 'rr.receipts.v1')
    blocker.rmdir()
    assert defer() == 'cancelled', 'the same CAS must succeed after storage repair'
    assert daemon.call('d.custom', hash_, 'retrackers-retry') == terminal
    assert 'retries exhausted' in daemon.call('d.message', hash_)
    assert daemon.call('system.retrackers.original_claim', '', hash_) == 'none'
    assert daemon.call('d.custom', hash_, 'retrackers-queued').endswith(queue)


CAPSULE_SUFFIXES = ('.rollback.torrent', '.rollback.torrent.rtorrent',
                    '.rollback.torrent.libtorrent_resume', '.benc', '.backup.benc', '.target')


def stale_capsule_temp(daemon):
    # A killed publisher leaves unpublished ".<name>.tmp.<pid>[.<n>]" files.
    # Startup removes our own temporaries whatever PID wrote them, and a later
    # capture never collides with such a name of the current PID.
    journal = daemon.session / '.retrackers-migration'
    hash_ = daemon.fixture('stale-capsule-temp')
    enqueue(daemon, hash_)
    pid = daemon.call('system.pid')

    def plant(directory, name, mode=0o600):
        path = directory / name
        path.write_bytes(b'interrupted publication')
        path.chmod(mode)
        return path

    stale = [plant(journal, '.' + hash_ + '.rollback.torrent.tmp.' + str(pid)),
             plant(journal, '.' + hash_ + '.benc.tmp.' + str(pid) + '.3'),
             plant(journal, '.' + hash_ + '.preclaim.receipt.tmp.77.12'),
             plant(daemon.session, '.' + hash_ + '.torrent.rtorrent.tmp.' + str(pid) + '.5'),
             # Session temporaries are created with the session mode, 0640 here.
             plant(daemon.session, '.' + hash_ + '.torrent.tmp.' + str(pid) + '.6', 0o640)]
    unsafe = [plant(journal, '.' + hash_ + '.target.tmp.' + str(pid) + '.9', 0o644),
              journal / ('.' + hash_ + '.backup.benc.tmp.' + str(pid) + '.4'),
              journal / ('.' + hash_ + '.target.tmp.' + str(pid) + '.8'),
              plant(journal, '.' + hash_ + '.benc.tmp.' + str(pid) + '.6'),
              plant(journal, '.' + hash_ + '.benc.tmp.' + str(pid) + '.7'),
              plant(daemon.session, '.' + hash_ + '.torrent.libtorrent_resume.tmp.' + str(pid) + '.7', 0o660)]
    unsafe[1].mkdir(mode=0o700)
    os.symlink('missing', unsafe[2])
    # A second link elsewhere, and another owner, are not our unpublished files.
    os.link(unsafe[3], daemon.directory / 'second-link')
    docker('exec', '--user', '0', daemon.name, 'chown', '1001:1001', '/data/.session/.retrackers-migration/' + unsafe[4].name)
    foreign = [plant(journal, '.' + hash_ + '.rollback.torrent.tmp.x'),
               plant(daemon.session, '.' + hash_ + '.torrent.tmp.' + str(pid)),
               plant(daemon.session, '.' + hash_ + '.other.tmp.1.1')]
    daemon.stop(kill=True)
    daemon.start()
    survivors = [path.name for path in stale if os.path.lexists(path)]
    assert not survivors, 'unpublished temporaries survived restart: ' + repr(survivors)
    lost = [path.name for path in unsafe + foreign if not os.path.lexists(path)]
    assert not lost, 'startup removed entries it does not own: ' + repr(lost)
    log = (daemon.directory / 'native.log').read_text()
    assert 'RR migration startup kept 6 temporary-named entries' in log, log[-2000:]
    assert unsafe[3].stat().st_nlink == 2 and unsafe[4].stat().st_uid == 1001
    # A crash in this same process lifetime leaves names with the current PID.
    pid = daemon.call('system.pid')
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    names = ['.' + hash_ + suffix + '.tmp.' + str(pid) + ('.' + str(n) if n else '')
             for suffix in CAPSULE_SUFFIXES for n in range(0, 65)]
    collisions = [plant(journal, name) for name in names if not os.path.lexists(journal / name)]
    daemon.call('d.retrackers.capture_erase', hash_, local, marker, hash_, tx, '0' * 64)
    assert hash_ not in [r[0] for r in daemon.call('d.multicall2', '', 'main', 'd.hash=')]
    for suffix in CAPSULE_SUFFIXES:
        assert (journal / (hash_ + suffix)).stat().st_nlink == 1
    assert all(path.read_bytes() == b'interrupted publication' for path in collisions)


def shutdown_slow_tracker(daemon):
    # Shutdown must save before stopped announces can hang: a kill while the
    # tracker holds the first event=stopped request keeps every label edited
    # after the last explicit save.
    compile_fixture(daemon, 'stopped-tracker.cc', 'stopped-tracker')
    port = 45580
    docker('exec', '-d', daemon.name, '/data/stopped-tracker', str(port), '/data/tracker.ready',
           '/data/tracker-stopped')
    daemon.wait(lambda: (daemon.directory / 'tracker.ready').exists(), 'local tracker readiness')
    labels = {}
    for index in range(16):
        name = 'slow-stop-' + str(index)
        info = {'length': 8, 'name': name, 'piece length': 16384,
                'pieces': hashlib.sha1(b'xxxxxxxx').digest()}
        hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
        (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
        (daemon.directory / (name + '.torrent')).write_bytes(encode({
            'announce': f'http://127.0.0.1:{port}/announce', 'info': info}))
        daemon.call('load.start', '', '/data/' + name + '.torrent')
        labels[hash_] = 'latest-slow-label-' + str(index)
    daemon.wait(lambda: all(daemon.call('d.hash', h) == h for h in labels), 'tracker torrents loaded')
    daemon.wait(lambda: all((rows := daemon.call('t.multicall', h, '', 't.success_counter=', 't.is_busy='))
                            and all(row[0] > 0 and row[1] == 0 for row in rows) for h in labels),
                'initial announces accepted', timeout=60)
    daemon.call('session.save')
    daemon.wait(lambda: all((daemon.session / (h + '.torrent.rtorrent')).exists() for h in labels),
                'initial session triples')
    for hash_, label in labels.items():
        daemon.call('d.custom1.set', hash_, label)
    docker('kill', '--signal', 'SIGINT', daemon.name)
    daemon.wait(lambda: (daemon.directory / 'tracker-stopped').exists(), 'first held stopped announce')
    running = docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip()
    docker('kill', daemon.name)
    assert running == 'true', 'daemon exited before its held stopped announce could be cut'
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                'killed daemon')
    assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '137'
    docker('rm', daemon.name)
    daemon.start()
    lost = [h for h, label in labels.items() if daemon.call('d.custom1', h) != label]
    assert not lost, f'{len(lost)}/{len(labels)} labels lost while a stopped announce was held'
    print(f'  labels kept with a held stopped announce: {len(labels)}/{len(labels)}', flush=True)


def assert_saves_intact(daemon, hashes):
    errors = [line for line in (daemon.directory / 'native.log').read_text().splitlines()
              if 'Storage errors' in line]
    assert not errors, errors
    missing = [h + suffix for h in hashes for suffix in ('.torrent', '.torrent.rtorrent',
               '.torrent.libtorrent_resume') if not (daemon.session / (h + suffix)).exists()]
    assert not missing, 'torn session triples: ' + repr(missing)
    staging = sorted(x.name for x in daemon.session.iterdir() if x.name.endswith('.new'))
    assert not staging, 'overlapping saves left staging files: ' + repr(staging)


def session_save_overlap(daemon):
    # Two saves of one download share its fixed ".new" staging names. Full and
    # resume saves of a torrent with many files, requested back to back, must
    # run one after the other; overlapping writers unlinked each other's
    # staging files and could leave a torn triple.
    info = {'name': 'save-overlap', 'piece length': 1 << 20,
            'files': [{'length': 1, 'path': ['d' + str(index // 100), 'f' + str(index)]}
                      for index in range(2000)]}
    info['pieces'] = b'\0' * 20
    hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
    daemon.call('load.raw', '', xmlrpc.client.Binary(encode({'info': info})))
    daemon.wait(lambda: daemon.call('d.hash', hash_) == hash_, 'large torrent load')
    time.sleep(2)
    for _ in range(20):
        daemon.call('system.multicall', [{'methodName': method, 'params': [hash_]}
                                         for method in ('d.save_full_session', 'd.save_resume') * 3])
    time.sleep(3)
    assert_saves_intact(daemon, [hash_])


def session_save_overlap_held(daemon):
    # The same rule with every save held between staging and renames, so a
    # mutation that lets saves of one path overlap fails deterministically.
    hashes = [daemon.fixture('save-overlap-' + str(index), start=False) for index in range(4)]
    daemon.call('session.save')
    daemon.call('system.multicall', [{'methodName': 'd.save_full_session', 'params': [hash_]}
                                     for hash_ in hashes])
    daemon.call('session.save')
    time.sleep(4)
    assert_saves_intact(daemon, hashes)


def shutdown_storage_errors(daemon, signal='SIGTERM'):
    # Shutdown flushes share the session thread's storage-error policy: the
    # first error is logged with its text and later ones are counted, instead
    # of one error line per torrent and flush. docker stop's SIGTERM, with no
    # tracker request pending, leaves the event loop before handle_shutdown()
    # and main() saves. SIGINT saves in handle_shutdown(); main() must not
    # save again, and the session cleanup must not count those failures twice.
    hashes = [daemon.fixture('storage-error-' + str(index), start=False) for index in range(12)]
    daemon.call('session.save')
    daemon.wait(lambda: all((daemon.session / (h + '.torrent.rtorrent')).exists() for h in hashes),
                'initial session triples')
    time.sleep(1)
    for hash_ in hashes:
        daemon.call('d.custom1.set', hash_, 'unsaved')
    daemon.session.chmod(0o2500)
    try:
        # The session thread fails these first: one line, eleven suppressed.
        daemon.call('session.save')
        time.sleep(2)
        if signal == 'SIGTERM':
            daemon.stop()
        else:
            docker('kill', '--signal', signal, daemon.name)
            daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                        'daemon exit after ' + signal)
            assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '0'
            docker('rm', daemon.name)
    finally:
        daemon.session.chmod(0o2700)
    lines = [line for line in (daemon.directory / 'native.log').read_text().splitlines()
             if 'Storage errors' in line]
    assert lines and 'failed to' in lines[0], lines
    # Upstream 0.16.26 prints one total for a flush; the fork printed it split
    # as "ignored:N, earlier ignored:M". Accept both and assert the exact sum:
    # every failed save is either a detailed line or counted in a summary,
    # twelve from the session thread and twelve from the save at exit (in
    # main() after SIGTERM, in handle_shutdown() after SIGINT).
    summaries = [re.search(r'flushing session data: ignored:(\d+)(?:, earlier ignored:(\d+))?$', line)
                 for line in lines if 'flushing session data' in line]
    assert summaries and all(summaries), lines
    detailed = [re.search(r'saving session data for download: ignored:(\d+) : ', line)
                for line in lines if 'flushing session data' not in line]
    assert all(detailed), lines
    accounted = len(detailed) + sum(int(match.group(1)) for match in detailed) + \
        sum(int(match.group(1)) + int(match.group(2) or 0) for match in summaries)
    assert accounted == 2 * len(hashes), f'{accounted} of {2 * len(hashes)} failed saves accounted: {lines}'
    assert len(lines) <= 3, f'{len(lines)} storage error lines for {len(hashes)} torrents'
    print(f'  storage error lines for {len(hashes)} torrents: {len(lines)}', flush=True)


def shutdown_partial_resume(daemon, hook=False):
    # The shutdown save follows the downloads' pause, so an incomplete active
    # download keeps real file mtimes in its resume data. A save made while it
    # is active writes mtime ~3 ("not trusted") and forces a recheck after the
    # restart; a kill while stopped announces are held keeps that save. The
    # hook variant adds the docker-rutorrent rc hook (session.save= in
    # event.system.shutdown): the saves it queues must wait for the pause too.
    compile_fixture(daemon, 'stopped-tracker.cc', 'stopped-tracker')
    port = 45581
    docker('exec', '-d', daemon.name, '/data/stopped-tracker', str(port), '/data/tracker.ready',
           '/data/tracker-stopped')
    daemon.wait(lambda: (daemon.directory / 'tracker.ready').exists(), 'local tracker readiness')
    hashes = []
    for index in range(4):
        name = 'partial-resume-' + str(index)
        info = {'length': 32768, 'name': name, 'piece length': 16384,
                'pieces': hashlib.sha1(b'a' * 16384).digest() + hashlib.sha1(b'b' * 16384).digest()}
        hashes.append(hashlib.sha1(encode(info)).hexdigest().upper())
        (daemon.directory / 'dl' / name).write_bytes(b'a' * 16384 + b'c' * 16384)  # Second piece wrong.
        (daemon.directory / (name + '.torrent')).write_bytes(encode({
            'announce': f'http://127.0.0.1:{port}/announce', 'info': info}))
        daemon.call('load.start', '', '/data/' + name + '.torrent')
    daemon.wait(lambda: all(daemon.call('d.is_hash_checked', h) == 1 and daemon.call('d.is_active', h) == 1
                            and daemon.call('d.completed_chunks', h) == 1 for h in hashes),
                'incomplete downloads active', timeout=60)
    daemon.wait(lambda: all((rows := daemon.call('t.multicall', h, '', 't.success_counter=', 't.is_busy='))
                            and all(row[0] > 0 and row[1] == 0 for row in rows) for h in hashes),
                'initial announces accepted', timeout=60)
    resume = lambda h: daemon.session / (h + '.torrent.libtorrent_resume')
    mtimes = lambda h: [int(value) for value in re.findall(rb'5:mtimei(-?\d+)e', resume(h).read_bytes())]
    daemon.call('session.save')
    daemon.wait(lambda: all(mtimes(h) == [~3] for h in hashes), 'active resume data marked untrusted')
    time.sleep(1)
    saved = {h: resume(h).stat().st_mtime_ns for h in hashes}
    if hook:
        daemon.call('method.set_key', '', 'event.system.shutdown', 'docker_rutorrent_early_save', 'session.save=')
    docker('kill', '--signal', 'SIGINT', daemon.name)
    daemon.wait(lambda: (daemon.directory / 'tracker-stopped').exists(), 'first held stopped announce')
    daemon.wait(lambda: all(resume(h).stat().st_mtime_ns > saved[h] for h in hashes), 'shutdown save')
    running = docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip()
    docker('kill', daemon.name)
    assert running == 'true', 'daemon exited before its held stopped announce could be cut'
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                'killed daemon')
    docker('rm', daemon.name)
    untrusted = {h: mtimes(h) for h in hashes if any(value < 0 for value in mtimes(h))}
    assert not untrusted, 'shutdown saved resume data from before the pause: ' + repr(untrusted)
    print(f'  paused resume data saved: {len(hashes)}/{len(hashes)}', flush=True)


SESSION_SUFFIXES = ('.torrent', '.torrent.rtorrent', '.torrent.libtorrent_resume')


def session_files(daemon, hash_):
    return [daemon.session / (hash_ + suffix) for suffix in SESSION_SUFFIXES]


def file_modes(paths):
    return {path.name: oct(path.stat().st_mode & 0o7777) for path in paths}


def restart_with_rc(daemon, *lines):
    # Options only an rc can carry: replace the daemon the harness started.
    docker('rm', '-f', daemon.name)
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write(''.join(line + '\n' for line in lines))


def session_umask_refusal(daemon):
    # session.umask.set must keep group and other write masked (0022): another
    # UID could otherwise plant load commands in session files. A refused rc
    # value stops startup visibly; 0022 itself is accepted.
    rc = daemon.directory / 'test.rc'
    base = rc.read_text()
    for value in ('0002', '0020', '0022'):
        docker('rm', '-f', daemon.name)
        rc.write_text(base + 'session.umask.set=' + value + '\n')
        if value == '0022':
            daemon.start()
            assert daemon.call('session.umask') == 0o022
            continue
        daemon.run()
        daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                    'refused startup with session.umask.set=' + value)
        code = docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip()
        logs = docker('logs', daemon.name, check=False)
        output = logs.stdout + logs.stderr
        assert code == '255' and 'Session umask must mask group and other write permissions (0022).' in output, \
            (value, code, output[-300:])


def session_umask_saves(daemon):
    # session.umask.set=0027 is fixed at startup and gives the triples that
    # DownloadStorer writes mode 0640: asynchronous saves and the durable save
    # of an erasedata prepare alike. A restart loads such files.
    restart_with_rc(daemon, 'session.umask.set=0027')
    daemon.start()
    assert daemon.call('session.umask') == 0o027
    expect_fault(lambda: daemon.call('session.umask.set', '', 0o077), 'cannot be changed after startup')
    hashes = [daemon.fixture('umask-started'), daemon.fixture('umask-stopped', start=False)]
    daemon.call('session.save')
    files = [path for hash_ in hashes for path in session_files(daemon, hash_)]
    daemon.wait(lambda: all(path.exists() for path in files), 'session triples')
    assert set(file_modes(files).values()) == {'0o640'}, file_modes(files)
    daemon.stop()
    daemon.start()
    assert all(daemon.call('d.hash', hash_) == hash_ for hash_ in hashes)
    durable = daemon.fixture('umask-durable', start=False)
    files = session_files(daemon, durable)
    daemon.wait(lambda: all(path.exists() for path in files), 'durable fixture triple')
    time.sleep(1)
    for path in files:
        path.unlink()
    assert erasedata_call(daemon, 'prepare', erasedata_tuple(daemon, durable)) == 'prepared'
    assert set(file_modes(files).values()) == {'0o640'}, file_modes(files)


def session_umask_journal(daemon):
    # Under session.umask.set=0027 the ordinary triple follows the umask while
    # the retrackers journal copies stay 0600, the only mode their reader,
    # rr_migration_read_bytes(), admits: a claimed download's redirected late
    # save (.late.N.{a,b} copies) and a same-hash release, which reads its
    # .released copies back and removes them when it finalizes.
    restart_with_rc(daemon, 'session.umask.set=0027')
    daemon.start()
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    journal = daemon.session / '.retrackers-migration'
    hash_ = daemon.fixture('umask-claimed', start=False)
    local, marker, tx, incarnation, queue = enqueue(daemon, hash_)
    prefix = hash_ + '.claim.' + tx
    receipt = journal / (prefix + '.late.receipt')
    sequence = lambda: int(receipt.read_text().split(':')[4]) if receipt.exists() else 0
    first = sequence()
    daemon.call('d.custom1.set', hash_, 'umask-late')
    daemon.call('session.save')
    daemon.wait(lambda: sequence() > first, 'late save of the claimed download')
    copies = [journal / (prefix + '.late.' + str(sequence()) + '.' + slot + suffix)
              for slot in 'ab' for suffix in SESSION_SUFFIXES]
    assert set(file_modes(copies).values()) == {'0o600'}, file_modes(copies)
    ordinary = session_files(daemon, hash_)
    assert b'umask-late' in ordinary[1].read_bytes()
    assert set(file_modes(ordinary).values()) == {'0o640'}, file_modes(ordinary)
    job = same_hash_job(daemon, 'umask-release', paused=True, worker=False)
    candidate = load_candidate(daemon, job)
    assert daemon.call('d.retrackers.commit', job['hash'], job['hash'], job['local'], job['tx']) == 'committed'
    # The commit writes the ordinary triple itself; only a full save would
    # rewrite its .torrent file.
    committed = daemon.session / (job['hash'] + '.torrent')
    assert file_modes([committed]) == {committed.name: '0o640'}, file_modes([committed])
    assert daemon.call('d.retrackers.release_committed', job['hash'], job['tx'], candidate) == 'released'
    owner_restored(daemon, job, completed=True)


def session_mode_chmod_refused(daemon):
    # A file system that refuses chmod must not stop session saves under
    # session.umask.set: each file keeps the owner-only mode open() gave it,
    # the save completes, and the first failure of a run is logged once. Each
    # run below starts with a writer that has not reported yet: asynchronous
    # saves, the durable save of an erasedata prepare, a claimed download's
    # late save, and the startup rollback of a captured same-hash job, which
    # writes through rr_session_write_file(). Seccomp refuses only the modes
    # the umask asks for (0640, and 0440 for the lock in the last run), so
    # erasedata's own fchmod to 0600 still works.
    rules = [{'names': ['fchmod'], 'action': 'SCMP_ACT_ERRNO', 'errnoRet': 1,
              'args': [{'index': 1, 'value': 0o640, 'op': 'SCMP_CMP_EQ'}]},
             {'names': ['fchmodat'], 'action': 'SCMP_ACT_ERRNO', 'errnoRet': 1,
              'args': [{'index': 2, 'value': 0o640, 'op': 'SCMP_CMP_EQ'}]}]
    if daemon.seccomp:
        rules += NINEP_SECCOMP['syscalls']
    profile = daemon.directory / 'chmod-refused-seccomp.json'
    profile.write_text(json.dumps({'defaultAction': 'SCMP_ACT_ALLOW', 'syscalls': rules}))
    daemon.seccomp = str(profile)
    restart_with_rc(daemon, 'session.umask.set=0027')
    log = daemon.directory / 'native.log'  # Each start truncates it.
    reported = lambda: [line for line in log.read_text().splitlines() if 'Session file mode' in line]

    def run_reports(hash_):
        daemon.wait(lambda: reported(), 'session file mode report', timeout=10)
        time.sleep(.5)
        lines = reported()
        assert len(lines) == 1 and lines[0].endswith(
            ' 0640 could not be set, files stay owner-only; later failures are not logged: '
            'fchmod: Operation not permitted : /data/.session/' + hash_ + '.torrent'), lines

    # Run 1: asynchronous saves, the first from a new download's full save.
    daemon.start()
    plain = daemon.fixture('chmod-refused-plain', start=False)
    run_reports(plain)
    durable = daemon.fixture('chmod-refused-durable', start=False)
    claimed = daemon.fixture('chmod-refused-claimed', start=False)
    labels = {hash_: 'chmod-refused-' + hash_[:8] for hash_ in (plain, durable, claimed)}
    for hash_, label in labels.items():
        daemon.call('d.custom1.set', hash_, label)
    daemon.call('session.save')
    daemon.wait(lambda: all(label.encode() in session_files(daemon, hash_)[1].read_bytes()
                            for hash_, label in labels.items()), 'asynchronous saves', timeout=10)
    # Run 2: the durable save of an erasedata prepare.
    daemon.stop()
    daemon.start()
    assert erasedata_call(daemon, 'prepare', erasedata_tuple(daemon, durable)) == 'prepared'
    run_reports(durable)
    # Run 3: a claimed download's redirected late save, through its finish.
    daemon.stop()
    daemon.start()
    daemon.call('method.insert', '', 'rr.receipts.v1', 'multi|rlookup|static')
    local, marker, tx, incarnation, queue = enqueue(daemon, claimed)
    run_reports(claimed)
    labels[claimed] = 'chmod-refused-late'
    daemon.call('d.custom1.set', claimed, labels[claimed])
    daemon.call('session.save')
    daemon.wait(lambda: labels[claimed].encode() in session_files(daemon, claimed)[1].read_bytes(), 'late save',
                timeout=10)
    assert daemon.call('d.retrackers.finish_original', claimed, tx, incarnation) == 'finalized'
    assert daemon.call('d.retrackers.dequeue_original', claimed, tx, incarnation, queue) == 'dequeued'
    job = same_hash_job(daemon, 'chmod-refused-rollback', worker=False)
    labels[job['hash']] = 'label-' + job['name']
    assert len(reported()) == 1, reported()
    # Run 4: startup rolls the captured job back into the session directory.
    daemon.stop()
    daemon.start()
    daemon.wait(lambda: job['hash'] in [row[0] for row in daemon.call('d.multicall2', '', 'main', 'd.hash=')],
                'startup rollback of the captured job')
    run_reports(job['hash'])
    owner_restored(daemon, job, completed=False)
    files = [path for hash_ in labels for path in session_files(daemon, hash_)]
    assert set(file_modes(files).values()) == {'0o600'}, file_modes(files)
    leftovers = sorted(path.name for path in daemon.session.iterdir() if '.new' in path.name or '.tmp.' in path.name)
    assert not leftovers, 'unfinished session writes: ' + repr(leftovers)
    assert not [line for line in log.read_text().splitlines() if 'Storage errors' in line]
    # Run 5: such a file system also refuses the lock's 0440. The daemon still
    # starts, the lock stays owner-only and is the run's one report.
    rules += [{**rule, 'args': [{**rule['args'][0], 'value': 0o440}]} for rule in rules[:2]]
    profile.write_text(json.dumps({'defaultAction': 'SCMP_ACT_ALLOW', 'syscalls': rules}))
    daemon.stop()
    daemon.start()
    daemon.wait(lambda: reported(), 'session lock mode report', timeout=10)
    assert len(reported()) == 1 and reported()[0].endswith(
        ' 0440 could not be set, files stay owner-only; later failures are not logged: '
        'fchmod: Operation not permitted : /data/.session/rtorrent.lock'), reported()
    lock = daemon.session / 'rtorrent.lock'
    assert file_modes([lock]) == {lock.name: '0o600'}, file_modes([lock])
    lost = {hash_: daemon.call('d.custom1', hash_) for hash_, label in labels.items()
            if daemon.call('d.custom1', hash_) != label}
    assert not lost, 'labels lost after restart: ' + repr(lost)


def resume_failure_torrent(daemon, name):
    # ruTorrent's fastResume() shape, loaded _edited as ruTorrent trusts it:
    # every chunk done and the raw file mtimes, while path.utf-8 makes the
    # daemon open another name. libtorrent then clears that file's create flag
    # and the start fails "Could not open file".
    one, two = b'a' * 600, b'b' * 400
    root = daemon.directory / 'dl' / name
    (root / 'sub').mkdir(parents=True)
    (root / 'one.data').write_bytes(one)
    (root / 'sub' / 'two.data').write_bytes(two)
    info = {'name': name, 'piece length': 16384, 'pieces': hashlib.sha1(one + two).digest(),
            'files': [{'length': 600, 'path': ['one.data'], 'path.utf-8': ['selected.data']},
                      {'length': 400, 'path': ['sub', 'two.data']}]}
    files = [{'priority': 2, 'mtime': int((root / path).stat().st_mtime)} for path in ('one.data', 'sub/two.data')]
    h = hashlib.sha1(encode(info)).hexdigest().upper()
    daemon.call('load.raw_start_edited', '', xmlrpc.client.Binary(encode(
        {'info': info, 'libtorrent_resume': {'bitfield': 1, 'files': files}})))
    daemon.wait(lambda: daemon.call('d.hash', h) == h and daemon.call('d.is_hash_checked', h) == 1 and
                daemon.call('d.hashing', h) == 0, 'fast-resumed ' + name)
    return h


def resume_failure_visible(daemon):
    # rakshasa/rtorrent#2081: a start that fails says why, before the 'active'
    # removal hook runs, and leaves 'active', so scheduler.max_active admits
    # the next download. The state stays started, both scheduler loops count
    # the view rather than their attempts, and a later successful start
    # retires only that message.
    restart_with_rc(daemon, 'view.event_removed = active,((d.custom.set,seen,((d.message))))')
    daemon.start()
    daemon.call('scheduler.max_active.set', '', 1)
    active = lambda: sorted(row[0] for row in daemon.call('d.multicall2', '', 'active', 'd.hash='))
    failed = resume_failure_torrent(daemon, 'resume-failure')
    daemon.wait(lambda: daemon.call('d.message', failed).startswith('Could not resume download: '),
                'resume failure reported')
    message = daemon.call('d.message', failed)
    assert 'Could not open file' in message, message
    assert daemon.call('d.custom', failed, 'seen') == message, 'the active removal hook did not see the reason'
    assert [daemon.call(m, failed) for m in ('d.state', 'd.is_active')] == [1, 0]
    assert failed not in active(), 'failed start kept its active slot'
    healthy = daemon.fixture('resume-failure-healthy', start=False)
    daemon.call('d.message.set', healthy, 'independent note')
    daemon.call('d.start', healthy)
    daemon.wait(lambda: daemon.call('d.is_active', healthy) == 1, 'next download admitted to the freed slot')
    assert daemon.call('d.message', healthy) == 'independent note', 'a successful start cleared another message'
    # Started order: failed, then three downloads waiting for the one slot.
    waiting = [daemon.fixture('resume-failure-waiting-' + str(n)) for n in range(3)]
    assert active() == [healthy]
    daemon.call('d.stop', healthy)  # scheduler.simple.removed: failed is tried, then one fills the slot.
    assert active() == [waiting[0]], active()
    daemon.wait(lambda: daemon.call('d.is_active', waiting[0]) == 1, 'scheduler start after the failed attempt')
    daemon.call('scheduler.max_active.set', '', 2)
    daemon.call('scheduler.simple.update', waiting[0])  # Tries failed again, then fills one slot.
    assert active() == sorted(waiting[:2]), active()
    (daemon.directory / 'dl' / 'resume-failure' / 'selected.data').write_bytes(b'a' * 600)
    daemon.call('scheduler.max_active.set', '', 3)
    daemon.call('scheduler.simple.update', waiting[0])
    daemon.wait(lambda: daemon.call('d.is_active', failed) == 1, 'scheduler start of the repaired download')
    assert daemon.call('d.message', failed) == '', daemon.call('d.message', failed)
    assert active() == sorted([failed] + waiting[:2]), active()


def resume_erasedata_hold(daemon):
    # The 0.16.27 merge decision for #2081: an erasedata hold that reaches
    # resume() through the scheduler keeps its own message, as the RPC
    # preflight sets it; a hold is not a failed start, so the download is not
    # queued for hashing or added to 'active', and the log names it a hold.
    # Once the intent is cancelled, the same scheduler path starts the
    # download. An intent that cannot be read holds it as visibly.
    daemon.call('scheduler.max_active.set', '', 0)
    h = daemon.fixture('resume-erasedata-hold')
    assert [daemon.call(m, h) for m in ('d.state', 'd.is_active')] == [1, 0]
    values = erasedata_tuple(daemon, h)
    assert erasedata_call(daemon, 'prepare', values) == 'prepared'
    daemon.call('scheduler.max_active.set', '', 5)
    active = lambda: [row[0] for row in daemon.call('d.multicall2', '', 'active', 'd.hash=')]
    daemon.call('scheduler.simple.update', h)
    message = daemon.call('d.message', h)
    assert message.startswith('erasedata: recovery held: ') and h + '.erasedata' in message, message
    assert [daemon.call(m, h) for m in ('d.state', 'd.is_active', 'd.hashing')] == [1, 0, 0]
    assert h not in active(), 'a held download took an active slot'
    log = lambda: (daemon.directory / 'native.log').read_text()
    assert 'resume held : erasedata: recovery held: ' in log(), 'hold not logged as a hold'
    assert 'could not resume download : erasedata' not in log(), 'hold logged as a failed start'
    assert erasedata_call(daemon, 'cancel', values) == 'cancelled'
    daemon.call('scheduler.simple.update', h)
    daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'scheduler start after cancellation')
    # An intent that cannot be read holds the download too, and says why.
    daemon.call('scheduler.max_active.set', '', 0)
    other = daemon.fixture('resume-erasedata-unreadable')
    assert erasedata_call(daemon, 'prepare', erasedata_tuple(daemon, other)) == 'prepared'
    (daemon.session / '.rutorrent-stop-intents' / (other + '.erasedata')).write_bytes(b'unreadable\n')
    daemon.call('d.message.set', other, '')
    daemon.call('scheduler.max_active.set', '', 5)
    daemon.call('scheduler.simple.update', other)
    message = daemon.call('d.message', other)
    assert message.startswith('erasedata: malformed-record; inspect ') and other + '.erasedata' in message, message
    assert [daemon.call(m, other) for m in ('d.state', 'd.is_active', 'd.hashing')] == [1, 0, 0]
    assert other not in active() and 'resume held : erasedata: malformed-record; inspect ' in log()


def resume_failure_hook_reentry(daemon, hook):
    # The #2081 re-entrancy guard: an 'active' removal hook that starts the
    # failed download again is refused while the failure is reported. The
    # start fails and is reported once instead of recursing until the stack
    # overflows, and the next start is not refused.
    restart_with_rc(daemon, 'view.event_removed = active,' + hook)
    daemon.start()
    active = lambda: [row[0] for row in daemon.call('d.multicall2', '', 'active', 'd.hash=')]
    failed = resume_failure_torrent(daemon, 'resume-reentry')
    daemon.wait(lambda: 'Could not open file' in daemon.call('d.message', failed), 'failure reported')
    time.sleep(.5)
    reports = (daemon.directory / 'native.log').read_text().count('could not resume download : ')
    assert reports == 1, 'failed start reported %d times' % reports
    message = daemon.call('d.message', failed)
    assert message.startswith('Could not resume download: Could not open file'), message
    assert [daemon.call(m, failed) for m in ('d.state', 'd.is_active')] == [1, 0] and failed not in active()
    healthy = daemon.fixture('resume-reentry-healthy')
    daemon.wait(lambda: daemon.call('d.is_active', healthy) == 1, 'start after the report')

CASES = {'erasedata-finished-deferred': lambda d: erasedata_finished_deferred(d, False),
         'erasedata-finished-deferred-last': lambda d: erasedata_finished_deferred(d, True),
         'view-filter-reentrant': view_filter_reentrant,
         'view-sort-reentrant': view_sort_reentrant,
         'view-filter-erases-other': view_filter_erases_other,
         'view-refusal-preserves-native-state': view_refusal_preserves_native_state,
         'view-events-replace-their-commands': view_events_replace_their_commands,
         'view-add-refused': view_add_refused,
         'insertion-event-erases': insertion_event_erases,
         'load-commands-erase': load_commands_erase,
         'load-command-string-erase': lambda d: load_commands_erase(d, one_string=True),
         'erasedata-cancel-view-filter': erasedata_cancel_view_filter,
         'erasedata-hash-initial-held': lambda d: erasedata_hash_completion(d, 1),
         'erasedata-hash-last-held': lambda d: erasedata_hash_completion(d, 2),
         'erasedata-prepared-recheck': erasedata_prepared_recheck,
         'erasedata-held-cancel': erasedata_held_cancel,
         'erasedata-held-cancel-erase': lambda d: erasedata_held_cancel(d, erase_hook=True),
         'erasedata-prepare-refusal': erasedata_prepare_refusal,
         'erasedata-crash-prepared': erasedata_uncertain_erase,
         'erasedata-crash-before-erase': erasedata_uncertain_erase,
         'erasedata-crash-after-erase': erasedata_uncertain_erase,
         'erasedata-unproven-session': erasedata_unproven_session,
         'erasedata-family-restart': erasedata_family_restart,
         'erasedata-shared-pool': erasedata_shared_pool,
         'erasedata-readd-revokes': erasedata_readd_revokes,
         'erasedata-prepared-restart': erasedata_prepared_restart,
         'erasedata-session-residue': erasedata_session_residue,
         'zero-infohash-refusal': zero_infohash_refusal, 'stop-cat': stop_cat, 'claim-restart': claim_restart,
         'claim-finish': claim_finish, 'owner-finalize': owner_finalize,
         'metadata-start': metadata_start, 'metadata-restart': metadata_restart,
         'metadata-marker-refusal': metadata_marker_refusal,
         'stale-counter': stale_counter,
         'unsafe-async-path': unsafe_async_path, 'hash-done-unsafe-path': hash_done_unsafe_path,
         'start-preflight': start_preflight,
         'erase-guard-preflight': erase_guard_preflight,
         # One verified session directory per pass (session_path.h).
         'pass-external-writer': pass_external_writer, 'pass-rpc-boundary': pass_rpc_boundary,
         'pass-iteration-boundary': pass_iteration_boundary,
         'session-replaced-mid-load': lambda d: session_changed_mid_load(d, 'session'),
         'ancestor-replaced-mid-load': lambda d: session_changed_mid_load(d, 'ancestor'),
         'ancestor-widened-mid-load': lambda d: session_changed_mid_load(d, 'ancestor-widened'),
         'session-widened-mid-load': lambda d: session_changed_mid_load(d, 'session-widened'),
         'sidecar-widened-mid-load': lambda d: session_changed_mid_load(d, 'sidecar-widened'),
         'ancestor-symlinked-mid-load': lambda d: session_changed_mid_load(d, 'ancestor-symlinked'),
         'planted-state-mid-load': lambda d: session_changed_mid_load(d, 'planted'),
         'rr-same-pass': lambda d: rr_same_pass(d, False),
         'rr-same-pass-created': lambda d: rr_same_pass(d, True)}
CASES.update({'rename-publication': rename_fallback, 'rename-einval': rename_fallback,
              'rename-enosys': rename_fallback, 'rename-eopnotsupp': rename_fallback,
              'uncaptured-remove': uncaptured_remove,
              'retry-cancel': retry_cancel, 'retry-wait': retry_wait,
              'retry-new-queue': retry_new_queue,
              'captured-remove': captured_remove,
              'partial-capture-remove': partial_capture_remove,
              'capture-existing-capsule': capture_existing_capsule, 'defer-crash': defer_crash,
              'defer-storage-failure': defer_storage_failure,
              'defer-late-failure': defer_late_failure,
              'defer-late-failure-cut': defer_late_failure_cut,
              'erase-storage-refusal': erase_storage_refusal,
              'enqueue-storage-refusal': enqueue_storage_refusal,
              'enqueue-storage-full': enqueue_storage_full,
              'late-save-schedule': late_save_schedule,
              'worker-death-erased': worker_death_erased,
              'worker-death-candidate': worker_death_candidate,
              'worker-death-committed': worker_death_committed,
              'worker-death-restart': worker_death_restart,
              'worker-death-reprocessed': worker_death_reprocessed,
              'worker-death-partial': worker_death_partial,
              'worker-death-loop': worker_death_loop,
              'capture-crash-intent': lambda daemon: capture_phase(daemon, 'intent', stop=False),
              'capture-crash-quiesced': lambda daemon: capture_phase(daemon, 'quiesced', stop=False),
              'capture-crash-erased': lambda daemon: capture_phase(daemon, 'erased', stop=False),
              'capture-crash-committed': lambda daemon: capture_phase(daemon, 'committed', stop=False),
              'capture-stop-erased': lambda daemon: capture_phase(daemon, 'erased', stop=True),
              'capture-stop-candidate': lambda daemon: capture_phase(daemon, 'candidate', stop=True),
              'capture-stop-committed': lambda daemon: capture_phase(daemon, 'committed', stop=True),
              'retry-cleared-dequeue': retry_cleared_dequeue,
              'pause-kept': pause_kept, 'release-erased-owner': release_erased_owner,
              'samehash-resume': samehash_resume,
              'samehash-resume-elsewhere': samehash_resume_elsewhere,
              'immediate-shutdown': immediate_shutdown,
              'move-no-adopter': move_no_adopter,
              'move-sync-failure': move_sync_failure,
              'move-publish-before': move_publication_crash,
              'move-publish-after': lambda daemon: move_publication_crash(daemon, after=True),
              'move-finish-crash': lambda daemon: move_publication_crash(daemon, finish=True),
              'move-claim-crash': move_claim_crash,
              'move-supersede-crash': lambda daemon: move_claim_crash(daemon, supersede=True), 'move-queue': move_queue, 'move-supersede': move_supersede, 'move-corrupt': move_corrupt, 'move-foreign-leaf': move_foreign_leaf,
              'move-outcome-acknowledgement': move_outcome_acknowledgement,
              'move-dispatch-record-isolation': move_dispatch_record_isolation,
              'move-finished-hook-refusal': move_finished_hook_refusal,
              'move-pool': move_pool, 'move-worker-exhaustion': move_worker_exhaustion, 'move-capture-restart': move_capture_restart, 'move-storage': move_storage,
              'samehash-prepared-prior': samehash_prepared_prior,
              'samehash-prepared-foreign': lambda daemon: samehash_prepared_prior(daemon, foreign=True),
              'erase-retire-batch': erase_retire_batch,
              'dispatcher-gate-busy': dispatcher_gate_busy,
              'dispatcher-gate-cost': dispatcher_gate_cost,
              'dispatcher-gate': dispatcher_gate,
              'stale-capsule-temp': stale_capsule_temp,
              'shutdown-slow-tracker': shutdown_slow_tracker,
              'shutdown-storage-errors': shutdown_storage_errors,
              'session-save-overlap': session_save_overlap,
              'session-save-overlap-held': session_save_overlap_held,
              'startup-hold-visible': startup_hold_visible,
              'shutdown-early-save': shutdown_early_save,
              'shutdown-hook-save': lambda daemon: shutdown_early_save(daemon, hook=True)})
CASES.update({'owner-cut-before': owner_cut, 'owner-cut-after': owner_cut,
              'owner-cut-retry': owner_cut_retry, 'owner-tombstone-cut': owner_tombstone_cut,
              'owner-tombstone-startup': owner_tombstone_startup})
CASES.update({'hash-status-after-repair': hash_status_after_repair})
# The 0.16.26 merge decisions: one shutdown save, after the pause, and
# session.umask.set with 0600 journal copies.
CASES.update({'shutdown-storage-errors-sigint': lambda daemon: shutdown_storage_errors(daemon, 'SIGINT'),
              'shutdown-partial-resume': shutdown_partial_resume,
              'shutdown-partial-resume-hook': lambda daemon: shutdown_partial_resume(daemon, hook=True),
              'session-umask-refusal': session_umask_refusal,
              'session-umask-saves': session_umask_saves,
              'session-umask-journal': session_umask_journal})
CASES.update({'session-mode-chmod-refused': session_mode_chmod_refused})
# The 0.16.27 merge: rakshasa/rtorrent#2081 next to the native erasedata hold.
CASES.update({'resume-failure-visible': resume_failure_visible,
              'resume-erasedata-hold': resume_erasedata_hold})
CASES.update({'resume-reentry-resume': lambda daemon: resume_failure_hook_reentry(daemon, '((d.resume))'),
              'resume-reentry-update': lambda daemon: resume_failure_hook_reentry(daemon, '((scheduler.simple.update))'),
              'resume-reentry-stop-start': lambda daemon: resume_failure_hook_reentry(daemon, '{(d.stop),(d.start)}')})


# Fork start-up hashing (doc/manual/startup-hashing.md): time-budgeted walks, the resume save
# a quick check skips, the startup-load record and libtorrent keeping a quick check's files open.
def payload_torrent(daemon, name, contents, bitfield=None, mtimes=None, announce=None, edited=True):
    # Real payload with fastResume-shaped resume data, loaded _edited as ruTorrent trusts it (or plain,
    # which drops the progress), so the edited load passes a quick check: by default the bitfield counts every piece. A path in mtimes was
    # written by the caller, inside the container.
    root = daemon.directory / 'dl' / name
    paths = list(contents)
    mtimes = dict(mtimes or {})
    for path in paths:
        if path not in mtimes:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(contents[path])
            mtimes[path] = int((root / path).stat().st_mtime)
    data = b''.join(contents[path] for path in paths)
    info = {'name': name, 'piece length': 16384,
            'pieces': b''.join(hashlib.sha1(data[o:o + 16384]).digest() for o in range(0, len(data), 16384)),
            'files': [{'length': len(contents[path]), 'path': path.split('/')} for path in paths]}
    files = [{'priority': 1, 'mtime': mtimes[path]} for path in paths]
    bitfield = len(info['pieces']) // 20 if bitfield is None else bitfield
    hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
    daemon.call('load.raw_start_edited' if edited else 'load.raw_start', '', xmlrpc.client.Binary(encode(
        {'info': info, 'libtorrent_resume': {'bitfield': bitfield, 'files': files}, **({'announce': announce} if announce else {})})))
    daemon.wait(lambda: daemon.call('d.hash', hash_) == hash_ and daemon.call('d.is_active', hash_) == 1,
                'started ' + name)
    return hash_


def plain_load_progress_visible(daemon):
    # 0.16.29 drops the resume bitfield of a plain load.* (28f31eab): native
    # names the download whose start therefore hashes its data; an _edited
    # load keeps its progress and stays quiet.
    plain = payload_torrent(daemon, 'plain-progress', {'a': b'xxxxxxxx'}, edited=False)
    edited = payload_torrent(daemon, 'edited-progress', {'a': b'yyyyyyyy'})
    info = {'name': 'plain-bare', 'piece length': 16384, 'length': 8,
            'pieces': hashlib.sha1(b'zzzzzzzz').digest()}
    bare = hashlib.sha1(encode(info)).hexdigest().upper()
    daemon.call('load.raw', '', xmlrpc.client.Binary(encode({'info': info})))
    daemon.wait(lambda: daemon.call('d.hash', bare) == bare, 'loaded plain-bare')
    log = (daemon.directory / 'native.log').read_text()
    assert 'Resume progress not trusted: ' + plain + ': ' in log, log[-2000:]
    assert 'Resume progress not trusted: ' + edited not in log, log[-2000:]
    assert 'Resume progress not trusted: ' + bare not in log, log[-2000:]
    # Session loads keep their own progress: the restarted daemon reports none.
    daemon.call('session.save')
    daemon.stop()
    daemon.start()
    daemon.wait(lambda: daemon.call('d.is_active', plain) == 1, 'plain-progress restored')
    assert 'Resume progress not trusted: ' not in (daemon.directory / 'native.log').read_text()


CASES.update({'plain-load-progress-visible': plain_load_progress_visible})


def move_replay_callback(daemon, action):
    call = daemon.call
    job = 'a' * 32
    other_job = 'b' * 32
    other = daemon.fixture('move-replay-other', start=False)
    other_receipt = call('d.stop_close_claim', other, other_job)
    running = action in ('start', 'stop', 'directory')
    h = daemon.fixture('move-replay-owner', start=running)
    if running:
        daemon.wait(lambda: call('d.is_active', h) == 1, 'active before Move')
    else:
        call('d.open', h)
    receipt = call('d.stop_close_claim', h, job)
    token = receipt.split('|')[0]
    assert receipt.split('|')[1:4] == (['1', '1', '1'] if running else ['0', '1', '0']), receipt
    state = lambda: [call(name, h) for name in ('d.state', 'd.is_open', 'd.is_active')]
    phase = lambda: call('d.stop_close_claim_state', h, job)
    assert state() == [0, 0, 0]
    pid = call('system.pid')
    if action == 'done':
        assert call('d.open_if_stop_close_claim', h, token) == 1
        assert state() == [0, 1, 0]
        assert phase() == 'done|O|' + receipt
        restart_clean(daemon,
                      'method.set_key=event.download.opened,move_reclose,"d.custom1.set=opened;d.close="',
                      'method.set_key=event.download.inserted_session,move_tail,"d.custom2.set=after"')
        pid = call('system.pid')
        assert call('d.custom1', h) == 'opened'
        assert call('d.custom2', h) == ''
        assert state() == [0, 0, 0]
        assert phase() == 'done|O|' + receipt
        assert call('d.message', h) == ('Stop claim terminal replay held startup: '
                                        'stop claim: DONE open replay did not restore open state')
        assert call('d.replay_stop_close_claim', h, job) == 0
        assert call('d.message', h) == ''
    elif action == 'erasedata':
        # The restoring owner may open its target, not start an erase of it.
        values = erasedata_tuple(daemon, h)
        call('method.set_key', '', 'event.download.opened', 'move_ed', 'system.erasedata.prepare=' + ','.join(values))
        assert call('d.open_if_stop_close_claim', h, token) == 1
        call('method.set_key', '', 'event.download.opened', 'move_ed')
        assert erasedata_call(daemon, 'state', values)['phase'] == 'missing'
        assert not call('d.message', h).startswith('erasedata:')
        assert phase() == 'done|O|' + receipt
        assert state() == [0, 1, 0]
    elif action in ('close', 'stop'):
        event = 'hash_queued' if running else 'opened'
        call('method.set_key', '', 'event.download.' + event, 'move_stop', 'd.custom1.set=entered;d.' + action + '=')
        method = 'd.start_if_stop_close_claim' if running else 'd.open_if_stop_close_claim'
        expect_fault(lambda: call(method, h, token), 'stop claim:')
        assert call('d.custom1', h) == 'entered'
        assert phase() == ('terminal|S|' if running else 'terminal|O|') + receipt
        assert state() == [0, 0, 0]
        assert call('d.hashing', h) == 0
        assert [h] not in call('d.multicall2', '', 'active', 'd.hash=')
        assert int(call('d.stop_generation', h)[-16:], 16) == int(token[-16:], 16) + 1
        call('method.set_key', '', 'event.download.' + event, 'move_stop')
        assert call('d.replay_stop_close_claim', h, job) == 0
        assert state() == [0, 0, 0]
    elif action == 'directory':
        # A handler that moves the root during the restore gets no DONE for
        # another root; the next replay puts the download back at the claimed one.
        root = call('d.directory', h)
        call('method.set_key', '', 'event.download.hash_queued', 'move_dir', 'd.directory.set=/data/dl/elsewhere/')
        expect_fault(lambda: call('d.start_if_stop_close_claim', h, token), 'stop claim: terminal replay found a different path')
        call('method.set_key', '', 'event.download.hash_queued', 'move_dir')
        assert call('d.directory', h).startswith('/data/dl/elsewhere')
        assert phase() == 'terminal|S|' + receipt
        assert call('d.replay_stop_close_claim', h, job) == 1
        assert phase() == 'done|S|' + receipt
        assert call('d.directory', h) == root
        daemon.wait(lambda: state() == [1, 1, 1], 'running at the claimed root')
    else:
        victim = other if action.startswith('other') else h
        nested = 'd.open=' if action == 'other-open' else 'd.erase='
        call('method.insert', '', 'test.move.erase', 'simple', 'd.custom1.set=entered;' + nested + ';d.custom2.set=after')
        command = 'test.move.erase='
        if action.startswith('other'):
            command = 'd.multicall.filtered=main,"equal=d.hash=,cat=' + other + '",test.move.erase='
        event = 'event.download.hash_queued' if running else 'event.download.opened'
        call('method.set_key', '', event, 'move_erase', command)
        method = 'd.start_if_stop_close_claim' if running else 'd.open_if_stop_close_claim'
        assert call(method, h, token) == 1
        assert call('d.custom1', victim) == 'entered'
        assert call('d.custom2', victim) == ''
        assert phase() == ('done|S|' if running else 'done|O|') + receipt
        if running:
            daemon.wait(lambda: state() == [1, 1, 1], 'running after Move')
        else:
            assert state() == [0, 1, 0]
        expect_fault(lambda: call('d.erase', h), 'reserved')
    assert call('system.pid') == pid
    assert call('d.stop_close_claim_state', other, other_job) == 'active|' + other_receipt
    assert [call(name, other) for name in ('d.state', 'd.is_open', 'd.is_active')] == [0, 0, 0]
    assert sorted(call('download_list', '')) == sorted([h, other])


CASES.update({'move-replay-' + action: lambda daemon, action=action: move_replay_callback(daemon, action)
              for action in ('other', 'other-open', 'erase', 'start', 'stop', 'close', 'done', 'erasedata',
                             'directory')})


def move_replay_protected_root(daemon):
    # A load replays a terminal Move claim through the checking setter. A root that a
    # later directory.default protects holds the download and names the reason in
    # d.message; a replay that succeeds retires only that text.
    call = daemon.call
    job = 'a' * 32
    h = daemon.fixture('replay-protected', start=False)
    receipt = call('d.stop_close_claim', h, job)
    claim = daemon.session / '.rutorrent-stop-intents' / (h + '.claim')
    root = '/data/moved'
    daemon.stop()
    claim.write_text('T\n' + claim.read_text() + 'K\n' + '%04x:' % len(root) + root)
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write('directory.default.set=' + root + '/incoming\n')
    daemon.start()
    daemon.wait(lambda: startup_records(daemon), 'startup-load record')
    reason = "Download directory is protected: '" + root + "/incoming'."
    log = (daemon.directory / 'native.log').read_text()
    assert 'Stop claim terminal replay held startup: ' + h + ': ' + reason in log, log[-2000:]
    expect_fault(lambda: call('d.replay_stop_close_claim', h, job), reason)
    assert call('d.message', h) == 'Stop claim terminal replay held startup: ' + reason
    assert call('d.stop_close_claim_state', h, job) == 'terminal|K|' + receipt
    assert call('d.directory', h) == '/data/dl'
    call('directory.default.set', '', '/data/dl')
    assert call('d.replay_stop_close_claim', h, job) == 0
    assert call('d.stop_close_claim_state', h, job) == 'done|K|' + receipt
    assert call('d.directory', h) == root
    assert call('d.message', h) == ''
    call('d.message.set', h, 'independent')
    assert call('d.replay_stop_close_claim', h, job) == 0
    assert call('d.message', h) == 'independent'


CASES.update({'move-replay-protected-root': move_replay_protected_root})


def directory_default_explicit(daemon):
    # Clients send directory.default itself on add and Move; its ancestors stay protected.
    default = daemon.call('directory.default')
    name = 'default-explicit'
    (daemon.directory / 'dl' / name).write_bytes(b'xxxxxxxx')
    info = fixture_info(name)
    h = hashlib.sha1(encode(info)).hexdigest().upper()
    (daemon.directory / (name + '.torrent')).write_bytes(encode({'info': info}))
    assert daemon.call('load.start', '', '/data/' + name + '.torrent',
                       'd.directory.set=' + default + '/', 'd.custom.set=tail,yes') == 0
    daemon.wait(lambda: daemon.call('d.hash', h) == h, 'explicit default load')
    daemon.wait(lambda: daemon.call('d.is_active', h) == 1, 'explicit default start')
    assert [daemon.call(m, h) for m in ('d.hashing_failed', 'd.message')] == [0, '']
    assert daemon.call('d.custom', h, 'tail') == 'yes'
    expect_fault(lambda: daemon.call('d.directory.set', h, str(pathlib.PurePosixPath(default).parent)), 'protected')
    m = daemon.fixture('default-claim', start=False, multi=True)
    token = daemon.call('d.stop_close_claim', m, 'a' * 32).split('|')[0]
    for method in ('d.directory.set', 'd.directory.base.set'):
        expect_fault(lambda: daemon.call(method, m, default + '/elsewhere'), 'reserved for a file operation')
    assert daemon.call('d.directory', m) == default.rstrip('/') + '/default-claim'
    assert daemon.call('d.directory.set_if_stop_close_claim', m, token, default) == 1
    assert daemon.call('d.directory', m) == default.rstrip('/') + '/default-claim'
    expect_fault(lambda: daemon.call('d.directory.base.set_if_stop_close_claim', m, token, default),
                 "Download directory is protected: '" + default + "'")
    # Only a single-file torrent may use the default itself as its base; the refusal stays visible.
    info = fixture_info('default-base', multi=True)
    b = hashlib.sha1(encode(info)).hexdigest().upper()
    (daemon.directory / 'default-base.torrent').write_bytes(encode({'info': info}))
    assert daemon.call('load.normal', '', '/data/default-base.torrent', 'd.directory.base.set=' + default) == 0
    daemon.wait(lambda: daemon.call('d.hash', b) == b, 'default base load')
    message = daemon.call('d.message', b)
    assert "Download directory is protected: '" + default + "'" in message, message


def load_refuses_move_claim(daemon):
    witness = daemon.fixture('claim-witness', start=False)
    daemon.call('d.stop', witness)
    pid = daemon.call('system.pid')
    info = fixture_info('reserved')
    hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
    claim = daemon.session / '.rutorrent-stop-intents' / (hash_ + '.claim')
    claim.write_text('a' * 32 + ':0000000000000001\n')
    claim.chmod(0o600)
    raw = xmlrpc.client.Binary(encode({'info': info}))
    daemon.call('load.raw_start', '', raw)
    error = 'RR load initialization refused: ' + hash_ + ': stop claim: download is reserved for a file operation'
    log = daemon.directory / 'native.log'
    daemon.wait(lambda: error in log.read_text() or hash_ in daemon.call('download_list', ''), 'reserved load')
    assert daemon.call('download_list', '') == [witness]
    assert log.read_text().count(error) == 1
    claim.unlink()
    daemon.call('load.raw_start', '', raw)
    daemon.wait(lambda: daemon.call('d.hash', hash_) == hash_, 'retry after lease release')
    assert daemon.call('system.pid') == pid and daemon.call('d.hash', witness) == witness


def inserted_new_failure_keeps_download(daemon):
    # A throwing inserted_new handler (its key sorts before the old ~_save_full)
    # and a throwing creation command each leave a new download that survives a
    # normal restart, the latter stopped; both failures reach the errors log.
    daemon.call('method.set_key', '', 'event.download.inserted_new', 'j9_throw', 't.url=')
    hook = daemon.fixture('hook-failure')
    assert daemon.call('d.message', hook) == 'Download event action failed: Target of wrong type to generic command.'
    info = fixture_info('command-failure')
    command = hashlib.sha1(encode(info)).hexdigest().upper()
    (daemon.directory / 'command-failure.torrent').write_bytes(encode({'info': info}))
    daemon.call('load.start', '', '/data/command-failure.torrent', 'd.j9_no_such_command=')
    daemon.wait(lambda: daemon.call('d.hash', command) == command, 'load command-failure')
    assert 'Command on torrent creation failed' in daemon.call('d.message', command)
    docker('kill', '--signal', 'SIGINT', daemon.name)
    daemon.wait(lambda: docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'false',
                'normal shutdown')
    assert docker('inspect', '-f', '{{.State.ExitCode}}', daemon.name).stdout.strip() == '0'
    docker('rm', daemon.name)
    log = (daemon.directory / 'native.log').read_text()  # The restart reopens the log.
    assert log.count('Download event action failed: ' + hook + ': Target of wrong type') == 1, log[-2000:]
    assert any(command in line for line in log.splitlines() if 'Command on torrent creation failed: ' in line), \
        log[-2000:]
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write('log.add_output="session_events","native"\n')
    daemon.start()
    daemon.wait(lambda: startup_records(daemon), 'startup-load record')
    listed = daemon.call('download_list', '')
    for hash_ in (hook, command):
        assert hash_ in listed, (hash_, sorted(p.name for p in daemon.session.iterdir()))
    assert daemon.call('d.state', command) == 0, 'a download whose creation failed restarted started'
    # A session load does not request a full save of what it just loaded.
    saves = [line for line in (daemon.directory / 'native.log').read_text().splitlines()
             if 'requesting save : ' in line and hook in line]
    assert not saves, saves


def inserted_new_save_follows_handlers(daemon):
    # The session save snapshots a download after every inserted_new handler:
    # a value one sets survives a crash once that save is written. A download
    # a handler erases is not saved back into the session.
    daemon.call('method.set_key', '', 'event.download.inserted_new', 'j9_custom', 'd.custom.set=j9,kept')
    kept = daemon.fixture('handler-custom')
    daemon.call('method.set_key', '', 'event.download.inserted_new', 'j9_custom')
    daemon.call('method.set_key', '', 'event.download.inserted_new', 'j9_erase', 'd.erase=')
    info = fixture_info('handler-erased')
    erased = hashlib.sha1(encode(info)).hexdigest().upper()
    (daemon.directory / 'handler-erased.torrent').write_bytes(encode({'info': info}))
    daemon.call('load.start', '', '/data/handler-erased.torrent')
    daemon.wait(lambda: erased not in daemon.call('download_list', ''), 'handler erased its download')
    daemon.call('method.set_key', '', 'event.download.inserted_new', 'j9_erase')
    # The save is asynchronous; only its order is promised, so kill after it.
    saved = daemon.session / (kept + '.torrent.rtorrent')
    daemon.wait(lambda: saved.exists() and b'2:j94:kept' in saved.read_bytes() and
                not list(daemon.session.glob('*.new')), 'handler value saved')
    daemon.stop(kill=True)
    daemon.start()
    listed = daemon.call('download_list', '')
    assert kept in listed and daemon.call('d.custom', kept, 'j9') == 'kept', 'handler value lost on crash'
    assert erased not in listed, 'an erased download came back from the session'
    assert not list(daemon.session.glob(erased + '.torrent*')), sorted(p.name for p in daemon.session.iterdir())


CASES.update({'directory-default-explicit': directory_default_explicit,
              'load-refuses-move-claim': load_refuses_move_claim,
              'inserted-new-failure-keeps-download': inserted_new_failure_keeps_download,
              'inserted-new-save-follows-handlers': inserted_new_save_follows_handlers})


def startup_records(daemon):
    text = (daemon.directory / 'native.log').read_text(errors='replace')
    return [line[line.index('startup-load:'):] for line in text.splitlines() if 'startup-load:' in line]


def restart_clean(daemon, *lines):
    daemon.stop()
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write(''.join(line + '\n' for line in lines))
    daemon.start()
    daemon.wait(lambda: startup_records(daemon), 'startup-load record')


def startup_load_record(daemon):
    # One record per process, also for an empty session, and none for a later start. libtorrent
    # keeps the files of the quick checks open on start: one open per payload file.
    daemon.wait(lambda: startup_records(daemon), 'record of the empty session')
    empty = startup_records(daemon)[0]
    assert 'downloads=0 slices=0 total_ms=0 files_opened=0 files_closed=0' in empty, empty
    assert re.search(r' session_ms=\d+ longest_ms=0 longest_files=0$', empty), empty
    file_counts = [1, 3, 5]
    hashes = [payload_torrent(daemon, 'record-%d' % i,
                              {'f%d' % j: bytes([65 + j]) * 1000 for j in range(count)})
              for i, count in enumerate(file_counts)]
    restart_clean(daemon, 'method.set_key=event.download.inserted_session,slow_session,"execute.throw=sleep,0.15"',
                  'method.insert=e3.extra,simple,"execute.throw=sleep,0.20"',
                  'method.set_key=event.download.opened,slow,"execute.throw=sleep,0.15"',
                  'method.set_key=event.download.opened,extra,"branch=\\"equal=d.hash=,cat=' + hashes[2] + '\\",e3.extra=,cat=1"')
    record = startup_records(daemon)
    assert len(record) == 1 and ' slice_ms=100 slice_yield=0 skip_unchanged_save=1 downloads=3 slices=3 ' in ' ' + record[0] \
        and ' files_opened=9 files_closed=0 ' in record[0], record
    timings = re.search(r' session_ms=(\d+) longest_ms=(\d+) longest_files=(\d+)$', record[0])
    assert timings and int(timings[1]) >= 100 and int(timings[2]) >= 300 and int(timings[3]) == 5, record
    assert [daemon.call('d.is_active', hash_) for hash_ in hashes] == [1, 1, 1]
    daemon.call('d.stop', hashes[0])
    daemon.call('d.close', hashes[0])
    daemon.call('d.start', hashes[0])
    daemon.wait(lambda: daemon.call('d.is_active', hashes[0]) == 1, 'later start')
    time.sleep(.5)
    assert startup_records(daemon) == record, startup_records(daemon)


def startup_preopened_record(daemon):
    hash_ = payload_torrent(daemon, 'preopened', {'a': b'A' * 1024, 'b': b'B' * 2048})
    restart_clean(daemon, 'method.set_key=event.download.inserted_session,0_delay,"execute.throw=sleep,0.15"',
                  'method.set_key=event.download.inserted_session,1_open,d.open=')
    record = startup_records(daemon)
    assert daemon.call('d.is_active', hash_) == 1
    assert len(record) == 1 and ' downloads=0 slices=0 ' in record[0], record
    timings = re.search(r' session_ms=(\d+) longest_ms=0 longest_files=0$', record[0])
    assert timings and int(timings[1]) >= 100, record


def startup_mtime_resume(daemon):
    # A file whose mtime changed while its download was closed takes a full check, and hash_done()
    # saves its progress even though the download passed a quick check at boot. The next start is a
    # quick check only.
    hash_ = payload_torrent(daemon, 'mtime', {'f0': b'a' * 20000, 'f1': b'b' * 20000})
    restart_clean(daemon, 'log.add_output="storage_events","native"', 'log.add_output="resume_data","native"')
    daemon.call('d.stop', hash_)
    daemon.call('d.close', hash_)
    path = daemon.directory / 'dl' / 'mtime' / 'f1'
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 100))
    daemon.call('d.start', hash_)
    daemon.wait(lambda: daemon.call('d.is_active', hash_) == 1, 'start after a full check')
    log = (daemon.directory / 'native.log').read_text()
    checked = log.rindex('hash_checker : completed')
    assert 'quick:0' in log[log.rindex('hash_checker : start'):checked], log[-2000:]
    assert 'resume_save : file[1]' in log[checked:log.index('download : starting', checked)], log[checked:]
    restart_clean(daemon)
    daemon.wait(lambda: daemon.call('d.is_active', hash_) == 1, 'start after the restart')
    checks = [line for line in (daemon.directory / 'native.log').read_text().splitlines() if 'hash_checker : start' in line]
    assert checks and all('quick:1' in line for line in checks), checks


def startup_skip_switch(daemon):
    # skip_unchanged_save=1 skips resume_save_progress() after a quick check that changed
    # nothing; 0 saves as upstream does.
    payload_torrent(daemon, 'skip', {'f0': b'a' * 1000, 'f1': b'b' * 2000})
    saves = lambda: (daemon.directory / 'native.log').read_text().count('resume_save : file[')
    restart_clean(daemon, 'log.add_output="resume_data","native"')
    assert saves() == 0, saves()
    restart_clean(daemon, 'pieces.hash.skip_unchanged_save.set=0')
    assert saves() == 2, saves()
    assert ' skip_unchanged_save=0 ' in startup_records(daemon)[0], startup_records(daemon)


def startup_slices(daemon, yield_):
    # Each open takes longer than the 100 ms budget, so every walk opens one download. RPC answers
    # between walks see the load half done with either slice_yield: hash_done() and view changes
    # are main-thread callbacks, and RPC callbacks run before them.
    hashes = slow_open_load(daemon, 'slice', 'pieces.hash.slice_yield.set=%d' % yield_)
    seen = []
    while not startup_records(daemon):
        rows = daemon.call('d.multicall2', '', 'main', 'd.is_active=')
        seen.append(sum(row[0] for row in rows) if len(rows) == len(hashes) else None)
    partial = [count for count in seen if count is not None and count < len(hashes)]
    assert partial, seen
    record = startup_records(daemon)[0]
    assert ' downloads=6 slices=6 ' in record and int(record.split('total_ms=')[1].split()[0]) >= 900, record


def startup_slices_guard(daemon):
    # The budget ends a walk only after it quick-checked a download: when the first download of the
    # walk goes to a full check and its open spends the budget, the walk still opens the download
    # behind it. Every open spends the budget, so the four downloads take three walks.
    big = bytes(64 << 20)
    for i in range(4):
        payload_torrent(daemon, 'guard-%d' % i, {'f0': bytes([65 + i]) * 1000, 'f1': big})
    restart_clean(daemon)
    first = daemon.call('d.multicall2', '', 'main', 'd.name=')[0][0]
    daemon.stop()
    path = daemon.directory / 'dl' / first / 'f1'
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 100))
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write('method.set_key=event.download.opened,slow,"execute.throw=sleep,0.15"\n')
    daemon.start()
    daemon.wait(lambda: startup_records(daemon), 'startup-load record')
    assert ' downloads=4 slices=3 ' in startup_records(daemon)[0], startup_records(daemon)


def startup_record_shutdown(daemon):
    # A shutdown that begins between yielded walks ends the load early: no record claims it. A held
    # stopped announce keeps the daemon running through the scheduler passes after the shutdown.
    compile_fixture(daemon, 'stopped-tracker.cc', 'stopped-tracker')
    hashes = [payload_torrent(daemon, 'shutdown-%d' % i, {'f0': bytes([65 + i]) * 1000}, announce='http://127.0.0.1:45581/announce')
              for i in range(16)]
    daemon.stop()
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write('execute.nothrow.bg={/data/stopped-tracker,45581,/data/tracker.ready,/data/tracker-stopped}\n')
        rc.write('method.set_key=event.download.opened,slow,"execute.throw=sleep,0.15"\n')
        rc.write('pieces.hash.slice_yield.set=1\n')
    daemon.start()
    announced = lambda: any(daemon.call('t.multicall', h, '', 't.success_counter=')[0][0] > 0
                            for h in hashes if daemon.call('d.is_active', h) == 1)
    daemon.wait(lambda: announced() and sum(row[0] for row in daemon.call('d.multicall2', '', 'main', 'd.is_open=')) < 16,
                'an accepted announce during the yielded walks')
    daemon.call('system.shutdown.normal')
    daemon.wait(lambda: (daemon.directory / 'tracker-stopped').exists(), 'held stopped announce')
    time.sleep(.5)
    assert docker('inspect', '-f', '{{.State.Running}}', daemon.name).stdout.strip() == 'true'
    assert not startup_records(daemon), startup_records(daemon)


def startup_symlink_low_disk(daemon):
    # The files a quick check opened stay open on start, and their directory links are still
    # rebuilt: an incomplete download whose subdirectory links to a nearly full file system is
    # closed by close_low_diskspace.
    docker('rm', '-f', daemon.name)
    daemon.options = ['--tmpfs', '/small:size=1m,mode=1777']
    daemon.start()
    mtime = docker('exec', daemon.name, 'sh', '-c',
                   'mkdir /small/s && head -c 4000 /dev/zero | tr "\\0" b > /small/s/f1 && stat -c %Y /small/s/f1').stdout
    root = daemon.directory / 'dl' / 'symlink'
    root.mkdir(parents=True)
    (root / 's').symlink_to('/small/s')
    hash_ = payload_torrent(daemon, 'symlink', {'a/f0': b'a' * 4000, 's/f1': b'b' * 4000}, bitfield=0,
                            mtimes={'s/f1': int(mtime)})
    daemon.call('close_low_diskspace', '', 10 << 20)
    daemon.wait(lambda: daemon.call('d.is_open', hash_) == 0, 'low diskspace close')
    assert daemon.call('d.message', hash_) == 'Low diskspace.', daemon.call('d.message', hash_)


def payload_fds(daemon, name):
    listing = docker('exec', daemon.name, 'ls', '-l', '/proc/1/fd').stdout
    return sorted(line.split(' -> ', 1)[1] for line in listing.splitlines() if ' -> /data/dl/' + name + '/' in line)


def replace_file(daemon, name, path):
    target = daemon.directory / 'dl' / name / path
    (target.parent / (target.name + '.new')).write_bytes(target.read_bytes())
    os.rename(target.parent / (target.name + '.new'), target)


def keep_outcome(daemon, hash_, name):
    daemon.wait(lambda: daemon.call('d.is_active', hash_) == 1 or daemon.call('d.message', hash_) != '', 'start of ' + name)
    return daemon.call('d.is_active', hash_), daemon.call('d.message', hash_), payload_fds(daemon, name)


def startup_keep_deferred_start(daemon):
    # A completed download whose file is gone at boot passes its quick check and hash_done() stops
    # it. The data comes back, another file is replaced, and the user starts it: the start reopens
    # every file by path rather than keeping the descriptors of the boot walk.
    hash_ = payload_torrent(daemon, 'deferred', {'f0': b'a' * 20000, 'f1': b'b' * 20000})
    daemon.stop()
    root = daemon.directory / 'dl' / 'deferred'
    os.rename(root / 'f1', root / 'f1.away')
    daemon.start()
    daemon.wait(lambda: daemon.call('d.message', hash_).startswith('Download registered as completed'), 'stop by hash_done')
    assert daemon.call('d.is_open', hash_) == 1 and payload_fds(daemon, 'deferred') == ['/data/dl/deferred/f0'], \
        payload_fds(daemon, 'deferred')
    os.rename(root / 'f1.away', root / 'f1')
    replace_file(daemon, 'deferred', 'f0')
    daemon.call('d.start', hash_)
    active, message, fds = keep_outcome(daemon, hash_, 'deferred')
    assert (active, fds) == (1, ['/data/dl/deferred/f0', '/data/dl/deferred/f1']), (active, message, fds)


def startup_keep_opened_before(daemon, replace):
    # A download opened by d.open before its walk: the start after its quick check reopens the files
    # by path. A deleted file makes it refuse visibly; a file replaced with the same mtime is opened
    # anew instead of on the descriptor d.open took.
    hash_ = payload_torrent(daemon, 'opened', {'f0': b'a' * 20000, 'f1': b'b' * 20000})
    path = daemon.directory / 'dl' / 'opened' / 'f1'
    daemon.call('d.stop', hash_)
    daemon.call('d.close', hash_)
    daemon.call('d.open', hash_)
    if replace:
        times = (path.stat().st_atime, path.stat().st_mtime)
        replace_file(daemon, 'opened', 'f1')
        os.utime(path, times)
    else:
        os.unlink(path)
    daemon.call('d.start', hash_)
    active, message, fds = keep_outcome(daemon, hash_, 'opened')
    if replace:
        assert (active, fds) == (1, ['/data/dl/opened/f0', '/data/dl/opened/f1']), (active, message, fds)
    else:
        assert active == 0 and message.startswith('Could not resume download: Could not open file'), (active, message, fds)
        assert not path.exists()


def startup_keep_added(daemon):
    # A torrent added over complete data takes a full check and starts; a file deleted later is not
    # recreated: after a restart the download stops as registered completed, and the user's start
    # refuses visibly, as upstream does.
    data = b'a' * 20000 + b'b' * 20000
    info = {'name': 'added', 'piece length': 16384,
            'pieces': b''.join(hashlib.sha1(data[o:o + 16384]).digest() for o in range(0, len(data), 16384)),
            'files': [{'length': 20000, 'path': ['f0']}, {'length': 20000, 'path': ['f1']}]}
    hash_ = hashlib.sha1(encode(info)).hexdigest().upper()
    root = daemon.directory / 'dl' / 'added'
    root.mkdir(parents=True)
    (root / 'f0').write_bytes(data[:20000])
    (root / 'f1').write_bytes(data[20000:])
    daemon.call('load.raw_start', '', xmlrpc.client.Binary(encode({'info': info})))
    daemon.wait(lambda: daemon.call('d.is_active', hash_) == 1, 'start after the full check')
    os.unlink(root / 'f1')
    daemon.call('session.save')
    daemon.stop()
    daemon.start()
    daemon.wait(lambda: daemon.call('d.message', hash_).startswith('Download registered as completed'), 'stop by hash_done')
    daemon.call('d.start', hash_)
    active, message, fds = keep_outcome(daemon, hash_, 'added')
    assert active == 0 and message.startswith('Could not resume download: Could not open file'), (active, message, fds)
    assert not (root / 'f1').exists()


def startup_keep_stop_start(daemon):
    # d.stop leaves the files open; a deleted file makes the next start refuse, and after its return a
    # replaced file is opened by path.
    hash_ = payload_torrent(daemon, 'stopstart', {'f0': b'a' * 20000, 'f1': b'b' * 20000})
    root = daemon.directory / 'dl' / 'stopstart'
    daemon.call('d.stop', hash_)
    os.rename(root / 'f1', root / 'f1.away')
    daemon.call('d.start', hash_)
    active, message, fds = keep_outcome(daemon, hash_, 'stopstart')
    assert active == 0 and message.startswith('Could not resume download: Could not open file'), (active, message, fds)
    daemon.call('d.stop', hash_)
    os.rename(root / 'f1.away', root / 'f1')
    replace_file(daemon, 'stopstart', 'f0')
    daemon.call('d.start', hash_)
    daemon.wait(lambda: daemon.call('d.is_active', hash_) == 1, 'start after the return')
    assert payload_fds(daemon, 'stopstart') == ['/data/dl/stopstart/f0', '/data/dl/stopstart/f1'], payload_fds(daemon, 'stopstart')


def startup_keep_full_check(daemon):
    # A file deleted after the boot walk opened it, while its download goes to a full check, is not
    # kept open on start: the start refuses visibly.
    hash_ = payload_torrent(daemon, 'full', {'f0': b'a' * 20000, 'f1': b'b' * 20000})
    daemon.stop()
    path = daemon.directory / 'dl' / 'full' / 'f0'
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 100))
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write('method.set_key=event.download.opened,gone,"execute.throw=rm,/data/dl/full/f1"\n')
    daemon.start()
    active, message, fds = keep_outcome(daemon, hash_, 'full')
    assert active == 0 and message.startswith('Could not resume download: Could not open file'), (active, message, fds)


def startup_keep_check_hash(daemon):
    # d.check_hash on a started download restarts it with the stored default flags after a full
    # check; those never ask libtorrent to keep the files, so the start opens a file deleted during
    # the check anew by path instead of writing to the deleted one.
    hash_ = payload_torrent(daemon, 'rehash', {'f0': b'a' * 20000, 'f1': b'b' * 20000})
    daemon.call('method.set_key', '', 'event.download.opened', 'gone', 'execute.throw=rm,/data/dl/rehash/f1')
    daemon.call('d.check_hash', hash_)
    active, message, fds = keep_outcome(daemon, hash_, 'rehash')
    assert (active, fds) == (1, ['/data/dl/rehash/f0', '/data/dl/rehash/f1']), (active, message, fds)


def startup_slices_yield_full(daemon):
    # With slice_yield=1 the budget also ends a walk that opened downloads whose quick checks failed
    # (data newer than its resume data), so RPC is answered between their opens.
    hashes = [payload_torrent(daemon, 'full-%d' % i, {'f0': bytes([65 + i]) * 1000}) for i in range(6)]
    daemon.stop()
    for i in range(6):
        path = daemon.directory / 'dl' / ('full-%d' % i) / 'f0'
        os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 100))
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write('method.set_key=event.download.opened,slow,"execute.throw=sleep,0.15"\n')
        rc.write('pieces.hash.slice_yield.set=1\n')
    daemon.start()
    seen = []
    while not startup_records(daemon):
        rows = daemon.call('d.multicall2', '', 'main', 'd.is_open=')
        seen.append(sum(row[0] for row in rows) if len(rows) == len(hashes) else None)
    assert [count for count in seen if count is not None and count < len(hashes)], seen
    record = startup_records(daemon)[0]
    assert ' downloads=6 slices=6 ' in record, record
    daemon.wait(lambda: all(daemon.call('d.is_active', hash_) == 1 for hash_ in hashes), 'starts after the full checks')


CASES.update({'startup-load-record': startup_load_record,
              'startup-preopened-record': startup_preopened_record,
              'startup-mtime-resume': startup_mtime_resume,
              'startup-skip-switch': startup_skip_switch,
              'startup-slices-no-yield': lambda daemon: startup_slices(daemon, 0),
              'startup-slices-yield': lambda daemon: startup_slices(daemon, 1),
              'startup-slices-guard': startup_slices_guard,
              'startup-record-shutdown': startup_record_shutdown,
              'startup-symlink-low-disk': startup_symlink_low_disk,
              'startup-keep-deferred-start': startup_keep_deferred_start,
              'startup-keep-opened-deleted': lambda daemon: startup_keep_opened_before(daemon, False),
              'startup-keep-opened-replaced': lambda daemon: startup_keep_opened_before(daemon, True),
              'startup-keep-added': startup_keep_added,
              'startup-keep-stop-start': startup_keep_stop_start,
              'startup-keep-full-check': startup_keep_full_check,
              'startup-keep-check-hash': startup_keep_check_hash,
              'startup-slices-yield-full': startup_slices_yield_full})
def a5_stopped_record(daemon):
    hash_ = payload_torrent(daemon, 'stopped', {'a': b'A' * 1024})
    daemon.call('d.stop', hash_)
    daemon.call('d.close', hash_)
    restart_clean(daemon, 'method.set_key=event.download.inserted_session,0_delay,"execute.throw=sleep,0.15"')
    record = startup_records(daemon)
    assert daemon.call('d.is_active', hash_) == 0
    assert len(record) == 1 and ' downloads=0 slices=0 ' in record[0], record
    timings = re.search(r' session_ms=(\d+) longest_ms=0 longest_files=0$', record[0])
    assert timings and int(timings[1]) >= 100, record


def a5_first_walk_bound(daemon):
    hashes = [payload_torrent(daemon, 'bound-%d' % i, {'f0': bytes([65 + i]) * 1000}) for i in range(3)]
    restart_clean(daemon, 'method.set_key=event.download.inserted_session,slow_session,"execute.throw=sleep,0.15"',
                  'method.set_key=event.download.opened,slow,"execute.throw=sleep,1.0"')
    record = startup_records(daemon)
    assert len(record) == 1 and all(daemon.call('d.is_active', hash_) == 1 for hash_ in hashes), record
    timings = re.search(r' session_ms=(\d+) longest_ms=(\d+) longest_files=(\d+)$', record[0])
    assert timings and 100 <= int(timings[1]) < 1000 and int(timings[2]) >= 1000, record


def a5_max_not_last(daemon):
    file_counts = [1, 3, 5]
    hashes = [payload_torrent(daemon, 'mx-%d' % i, {'f%d' % j: bytes([65 + j]) * 1000 for j in range(count)})
              for i, count in enumerate(file_counts)]
    restart_clean(daemon)
    text = (daemon.directory / 'native.log').read_text(errors='replace')
    order = [line.split()[1].upper() for line in text.splitlines() if ' : download : opening :' in line]
    upper = [h.upper() for h in hashes]
    order = [h for h in order if h in upper]
    first = order[0]
    restart_clean(daemon, 'method.insert=a5.extra,simple,"execute.throw=sleep,0.30"',
                  'method.set_key=event.download.opened,slow,"execute.throw=sleep,0.05"',
                  'method.set_key=event.download.opened,extra,"branch=\\"equal=d.hash=,cat=' + first + '\\",a5.extra=,cat=1"')
    text = (daemon.directory / 'native.log').read_text(errors='replace')
    order2 = [h for h in (line.split()[1].upper() for line in text.splitlines() if ' : download : opening :' in line) if h in upper]
    assert len(order2) == len(upper) and set(order2) == set(upper) and order2[-1] != first, (order, order2)
    record = startup_records(daemon)
    timings = re.search(r' longest_ms=(\d+) longest_files=(\d+)$', record[0])
    assert timings and int(timings[1]) >= 300 and int(timings[2]) == file_counts[upper.index(first)], (record, first, order2)


CASES.update({'a5-stopped-record': a5_stopped_record, 'a5-first-walk-bound': a5_first_walk_bound,
              'a5-max-not-last': a5_max_not_last})


# libtorrent delivers hash_done() through a main-thread callback and RPC callbacks run first, so an
# RPC answer can find a download whose quick check passed and whose hash_done() is still pending.
# A command on it there must not stall the load: the walk goes on to the others.
WINDOW = 'and={d.is_open=,d.is_hash_checking=,not=$d.is_active=}'


def slow_open_load(daemon, name, *lines):
    hashes = [payload_torrent(daemon, '%s-%d' % (name, i), {'f0': bytes([65 + i]) * 1000}) for i in range(6)]
    daemon.stop()
    with open(daemon.directory / 'test.rc', 'a') as rc:
        rc.write('method.set_key=event.download.opened,slow,"execute.throw=sleep,0.15"\n')
        rc.write(''.join(line + '\n' for line in lines))
    daemon.start()
    return hashes


def window_act(daemon, *commands):
    hit = []
    while not hit and not startup_records(daemon):
        hit = daemon.call('d.multicall.filtered', '', 'main', WINDOW, 'd.hash=', *commands)
    assert hit, 'no answer saw a passed quick check waiting for hash_done()'
    daemon.wait(lambda: startup_records(daemon), 'startup-load record')
    return hit[0][0]


def window_neighbours(daemon, hashes, target):
    others = [h for h in hashes if h != target]
    daemon.wait(lambda: all(daemon.call('d.is_active', h) == 1 for h in others), 'neighbours started')
    assert daemon.call('system.pid') > 0
    print('PROBE window', target, startup_records(daemon)[0], flush=True)


def window_erase(daemon):
    hashes = slow_open_load(daemon, 'werase')
    target = window_act(daemon, 'd.erase=')
    window_neighbours(daemon, hashes, target)
    assert target not in daemon.call('download_list', '')
    for command in ('d.start', 'd.check_hash', 'd.erase'):
        try:
            daemon.call(command, target)
            raise AssertionError(command + ' accepted an erased download')
        except xmlrpc.client.Fault as fault:
            print('PROBE stale', command, fault.faultCode, fault.faultString, flush=True)


def window_stop(daemon):
    hashes = slow_open_load(daemon, 'wstop')
    target = window_act(daemon, 'd.stop=')
    window_neighbours(daemon, hashes, target)
    assert [daemon.call('d.state', target), daemon.call('d.is_active', target)] == [0, 0]
    daemon.call('d.start', target)
    daemon.wait(lambda: daemon.call('d.is_active', target) == 1, 'start after the stop')


def window_close(daemon):
    hashes = slow_open_load(daemon, 'wclose')
    target = window_act(daemon, 'd.stop=', 'd.close=')
    window_neighbours(daemon, hashes, target)
    daemon.call('d.start', target)
    daemon.wait(lambda: daemon.call('d.is_active', target) == 1, 'start after the close')


def window_check_hash(daemon):
    # d.check_hash there is ignored as on a download being checked: d.hashing is still initial, so
    # DownloadList::check_hash() leaves it, and the download starts from its one quick check.
    hashes = slow_open_load(daemon, 'wcheck', 'log.add_output="storage_events","native"')
    target = window_act(daemon, 'd.check_hash=')
    window_neighbours(daemon, hashes, target)
    daemon.wait(lambda: daemon.call('d.is_active', target) == 1, 'start after the ignored check')
    log = (daemon.directory / 'native.log').read_text(errors='replace')
    checks = [line for line in log.splitlines() if 'hash_checker : start' in line and target in line.upper()]
    assert len(checks) == 1 and 'quick:1' in checks[0], checks


def window_hash_done_erase(daemon):
    hashes = slow_open_load(daemon, 'whd', 'method.set_key=event.download.hash_done,erase,"branch=\\"equal=d.name=,cat=whd-2\\",d.erase="')
    victim = hashes[2]
    daemon.wait(lambda: startup_records(daemon), 'startup-load record')
    daemon.wait(lambda: victim not in daemon.call('download_list', ''), 'hash_done handler erased')
    window_neighbours(daemon, hashes, victim)


def window_close_files(daemon, command):
    # d.close.directly and a directory set close the files through DownloadList::close_files(): the
    # pending hash_done() is dropped and the hashing view does not change. With slice_yield=0 the
    # stopped walk schedules its own continuation, which reopens the download and reaches the others.
    hashes = slow_open_load(daemon, 'wfiles')
    target = window_act(daemon, command)
    window_neighbours(daemon, hashes, target)
    daemon.wait(lambda: daemon.call('d.is_active', target) == 1, 'start after the walk reopened it')


CASES.update({'window-erase': window_erase, 'window-stop': window_stop, 'window-close': window_close,
              'window-check-hash': window_check_hash, 'window-hash-done-erase': window_hash_done_erase,
              'window-close-directly': lambda daemon: window_close_files(daemon, 'd.close.directly='),
              'window-directory-base-set': lambda daemon: window_close_files(daemon, 'd.directory_base.set=$d.directory_base=')})


assert set(CUTS) <= set(CASES), set(CUTS) - set(CASES)


if __name__ == '__main__':
    arguments, cuts = [], False
    for argument in sys.argv[1:]:
        if argument == '--cuts':
            cuts = True
        elif argument == '--ninep':
            SETTINGS['seccomp'] = 'ninep'
        elif argument.startswith('--prefix='):
            SETTINGS['prefix'] = argument.split('=', 1)[1]
        elif argument.startswith('--label='):
            SETTINGS['labels'].append(argument.split('=', 1)[1])
        elif argument.startswith('--'):
            raise SystemExit('unknown option ' + argument + '\n' + __doc__)
        else:
            arguments.append(argument)
    if len(arguments) < 3:
        raise SystemExit(__doc__)
    image, tree, scratch = arguments[:3]
    unknown = [case for case in arguments[3:] if case not in CASES]
    if unknown:
        raise SystemExit('unknown case ' + ', '.join(unknown))
    if SETTINGS['seccomp']:
        profile = pathlib.Path(scratch).resolve() / 'ninep-seccomp.json'
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(json.dumps(NINEP_SECCOMP))
        SETTINGS['seccomp'] = str(profile)
    selected = arguments[3:] or [case for case in CASES if cuts or case not in CUTS]
    failures = []
    for case in selected:
        daemon = Daemon(image, tree, scratch, case)
        try:
            daemon.start()
            CASES[case](daemon)
            print('PASS - ' + case, flush=True)
        except Exception as error:
            traceback.print_exc()
            failures.append(case)
            print('FAIL - ' + case + ': ' + str(error), flush=True)
            (daemon.directory / 'container.log').write_text(docker('logs', daemon.name, check=False).stdout)
        finally:
            docker('rm', '-f', daemon.name, check=False)
    raise SystemExit(bool(failures))
