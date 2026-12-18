"""Black-box regression tests for the repository or an installed prefix."""
from datetime import datetime, timezone
import fcntl
import http.server
import json
import os
from pathlib import Path
import plistlib
import re
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BIN = Path(sys.argv.pop(1)).resolve()
STUB = Path(__file__).with_name('fake-codex').resolve()
DONE = 'unique first reply\nwrote the file'
AUTH = 'Need help: please enter the PIN, then tell me to continue.\n  \n'  # a question is still `done`


def real(p):
    return os.path.realpath(p)


class Handler(http.server.BaseHTTPRequestHandler):
    def receive(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if self.path == '/disconnect':
            self.close_connection = True  # Drop the connection before sending any HTTP response.
            return
        code = int(self.path[1:])
        self.server.calls.append((self.command, code, json.loads(body) if body else {}))
        self.send_response(code, 'fixture')
        if 300 <= code < 400:
            self.send_header('Location', f'http://localhost:{self.server.server_port}/200')
        self.end_headers()

    do_POST = do_GET = receive

    def log_message(self, *args):
        pass


class Runs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / 'work'
        self.work.mkdir()
        self.task = self.root / 'task with spaces'
        self.task.write_text('snapshot me')
        self.trace = self.root / 'trace'
        self.trace.touch()
        self.home = self.root / 'config'
        (self.home / 'webhooks').mkdir(mode=0o700, parents=True)
        self.server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        self.server.calls = []
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.endpoint(200)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('RELAYBOT_', 'GIT_'))}
        self.env.update(RELAYBOT_LOCAL_ALERTS='0', HOME=str(self.root), RELAYBOT_CODEX_BIN=str(STUB), RELAYBOT_CLAUDE_BIN=str(STUB.with_name("fake-claude")),
                        CODEX_HOME=str(self.root / 'test codex home'), TRACE=str(self.trace),
                        WORK=str(self.work),
                        RELAYBOT_HOME=str(self.home), RELAYBOT_RUN_ROOT=str(self.root / 'runs'),
                        RELAYBOT_DEFAULT_WORKDIR=str(self.root / 'codex-for-grok'))

    def endpoint(self, code, bot='test'):
        cfg = dict(url=f'http://127.0.0.1:{self.server.server_port}/{code}', key='synthetic-test-value', bot=bot)
        path = self.home / 'webhooks' / (bot + '.json')
        path.write_text(json.dumps(cfg))
        path.chmod(0o600)

    def records(self):
        return [json.loads(x) for x in self.trace.read_text().splitlines()]

    def launch(self, backend='exec', task=None, resume=False, work=None, branch=None, bot='test', detach=False, sid_arg=None, **cfg):
        cfg.setdefault('reply', DONE)
        env = dict(self.env, FIXTURE=json.dumps(cfg), RELAYBOT_FORCE_EXEC='' if backend == 'app' else '1')
        runner = 'claude-run' if backend == 'claude' else 'codex-run'
        args = [str(BIN / runner), bot, str(work or self.work), str(task or self.task)]
        if detach:
            args.insert(1, '--detach')
        if resume:
            args.append('resume')
        if sid_arg is not None:
            args.append(sid_arg)
        if branch is not None:
            args.extend(['--worktree', branch])
        return subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def finish(self, proc, status, rc=0, delivered=True):
        out, err = proc.communicate(timeout=20)
        if isinstance(rc, tuple):  # either code is acceptable; check the one actually returned
            self.assertIn(proc.returncode, rc, out + err)
            rc = proc.returncode
        self.assertEqual(proc.returncode, rc, out + err)
        m = re.fullmatch(r'run_dir=(.+) exit=(\d+) session=(\S*) status=(\w+)', out.splitlines()[-1])
        self.assertIsNotNone(m, out)
        run, exit_code, sid, actual = m.groups()
        run = Path(run)
        self.assertEqual((int(exit_code), actual), (rc, status))
        self.assertEqual((run / 'exit').read_text().strip(), str(rc))
        self.assertEqual(json.loads((run / 'status.json').read_text())['status'], status)
        if delivered:
            self.assertEqual([c[2]['event'] for c in self.server.calls], [status])
        if self.server.calls:
            self.payload = self.server.calls[-1][2]
            self.message = self.payload['message']
        self.transport_calls = [(m, c) for m, c, _ in self.server.calls]
        self.server.calls.clear()
        return run

    def reject(self, proc):
        out, err = proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertTrue(err.strip(), 'no diagnostic')
        return err

    def test_statuses(self):
        legacy = 'old session text\nGROKBOT_STATUS: needs_auth enter PIN'
        for backend in ('exec', 'app'):
            for cfg, status, rc, reason in [
                (dict(), 'done', 0, 'unique first reply'),
                (dict(reply=AUTH), 'done', 0, 'enter the PIN'),        # questions are read from the reply
                (dict(reply=legacy), 'done', 0, 'enter PIN'),          # reply text is never parsed
                (dict(pause='needs_auth'), 'needs_auth', 0, 'explicit reason'),
                (dict(pause='blocked'), 'blocked', 0, 'explicit reason'),  # older sessions only
                (dict(early_done=True), 'done', 0, 'unique first reply'),
                (dict(reply=None), 'failed', 1, 'no reply'),
            ]:
                with self.subTest(backend=backend, cfg=cfg):
                    run = self.finish(self.launch(backend, **cfg), status, rc)
                    self.assertIn(reason.lower(), self.message.lower())
                    reply = cfg.get('reply', DONE) or ''
                    self.assertEqual(self.payload['reply'], reply)
                    self.assertEqual(self.payload['reply_file'], str(run / 'last.md') if reply else None)
                    self.assertEqual((self.payload['exit_code'], self.payload['session_id']), (rc, 'session-a'))
                    self.assertFalse(self.payload['reply_truncated'])
                    if cfg.get('early_done'):
                        self.assertTrue(any(r.get('premature_rc') for r in self.records()))
        self.finish(self.launch(pause='needs_auth', rc=7), 'failed', 7)
        run = self.finish(self.launch('app', approval=True), 'needs_auth')
        self.assertIn('approve this', (run / 'status.json').read_text())
        self.assertIn('approve this', self.message)
        self.finish(self.launch(reply='x' * 9000), 'done')
        self.assertEqual((len(self.payload['reply']), self.payload['reply_truncated']), (8000, True))

    def test_claude_pause_and_resume(self):
        self.task.write_bytes("  --flag $HOME\r\n修复\r\n\n".encode())
        for case, reason in [('permission', 'echo test'), ('question', 'Which format? (JSON, Text)')]:
            run = self.finish(self.launch('claude', case=case), 'needs_auth')
            self.assertTrue(run.name.startswith('claude-run-'))
            self.assertEqual(run.stat().st_mode & 0o777, 0o700)
            sid = self.payload['session_id']
            self.assertNotIn('claude --resume', self.message)
            self.assertNotIn('claude --desktop', self.message)
            self.assertIn(reason, self.message)
            self.assertEqual((self.payload['exit_code'], self.payload['reply'], self.payload['reply_file']),
                             (0, '', None))
            self.assertEqual((run / 'prompt.md').read_bytes(), self.task.read_bytes())
            self.assertEqual(self.records()[-1], dict(cwd=str(self.work), resume=None, skip_permissions=False,
                                                      input=self.task.read_bytes().decode()))
            follow = run / 'followup.md'
            follow.write_text('  继续')
            self.reject(self.launch(task=follow, resume=True))
            reply = '好' * 8001
            self.assertEqual(self.finish(self.launch('claude', task=follow, resume=True, reply=reply), 'done'), run)
            self.assertEqual(self.records()[-1], dict(cwd=str(self.work), resume=sid, skip_permissions=False, input='  继续'))
            self.assertEqual(self.payload['session_id'], sid)
            self.assertEqual(self.payload['reply'], reply[:8000])
            self.assertTrue(self.payload['reply_truncated'])
            self.assertEqual(Path(self.payload['reply_file']).read_text(), reply)
            mismatch = 'bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb'
            self.finish(self.launch('claude', task=follow, resume=True, result_sid=mismatch), 'failed', 1)
            self.assertEqual((self.payload['session_id'], self.payload['reply_file']), (sid, None))
            self.assertEqual(len((run / 'notified.jsonl').read_text().splitlines()), 3)
            (run / 'session').write_text('latest')
            self.reject(self.launch('claude', task=follow, resume=True))

    def test_claude_permission_opt_out(self):
        (self.home / 'config.env').write_text('RELAYBOT_CLAUDE_SKIP_PERMISSIONS=0\n')
        run = self.finish(self.launch('claude', case='permission', permission_mode='plan'), 'needs_auth')
        self.assertFalse(self.records()[-1]['skip_permissions'])
        turn = (run / 'pause').read_text().strip()
        self.assertIn(f'{turn} permissionMode: plan', (run / 'log.txt').read_text())
        self.assertNotIn('permission_question_turn', self.payload)

    def handoff(self, agent, run, workdir, **cfg):
        return subprocess.Popen([BIN / (agent + '-run'), '/handoff', run, workdir],
                                env=dict(self.env, FIXTURE=json.dumps(cfg)), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_claude_desktop_handoff(self):
        agents = self.sync_tools()
        workdir = self.root / 'project with spaces'
        run = self.finish(self.launch('claude', work=workdir), 'done')
        sid = self.payload['session_id']
        self.assertEqual(self.payload['message'], DONE)
        self.assertFalse(any('desktop' in r for r in self.records()))
        # Simulate the same directory lock used by an active relaybot turn.
        fd = os.open(run, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            proc = self.handoff('claude', run, workdir)
            self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
            self.assertIn('Waiting', proc.stdout.readline())
            self.assertFalse(any('desktop' in r for r in self.records()))
        finally:
            os.close(fd)
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertEqual(self.records()[-1], dict(desktop=sid, cwd=str(workdir)))
        self.assertEqual(len(list(agents.glob('*.plist'))), 1)
        self.assertEqual(self.server.calls, [])
        self.reject(self.handoff('claude', run, workdir, desktop_exit=1))

    def test_codex_desktop_handoff(self):
        agents = self.sync_tools()
        opener = self.root / ('open' if sys.platform == 'darwin' else 'xdg-open')
        opener.write_text('#!/usr/bin/env python3\nimport json, os, sys\n'
                          'with open(os.environ["TRACE"], "a") as f: print(json.dumps({"open": sys.argv[1:]}), file=f)\n')
        opener.chmod(0o755)
        run = self.finish(self.launch('app'), 'done')
        sid = self.payload['session_id']
        opened = dict(open=['codex://threads/' + sid])
        self.assertNotIn(opened, self.records())
        fd = os.open(run, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            (run / 'session').unlink()
            proc = self.handoff('codex', run, self.work)
            (run / 'session').write_text(sid + '\n')
            out, err = proc.communicate(timeout=5)
        finally:
            os.close(fd)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertIn(opened, self.records())
        self.assertEqual(len(list(agents.glob('*.plist'))), 1)
        self.reject(self.handoff('claude', run, self.work))
        (run / 'session').write_text('../other')
        self.reject(self.handoff('codex', run, self.work))
        (run / 'session').unlink()
        self.reject(self.handoff('codex', run, self.work))
        self.assertEqual(sum('open' in r for r in self.records()), 1)
        self.assertEqual(self.server.calls, [])

    def sync_command(self, agent, *args, success=True):
        proc = subprocess.run([BIN / (agent + '-run'), *args], env=self.env, capture_output=True,
                              text=True, timeout=10)
        self.assertEqual(proc.returncode == 0, success, proc.stdout + proc.stderr)
        return proc.stdout + proc.stderr

    def sync_tools(self):
        opener = self.root / ('open' if sys.platform == 'darwin' else 'xdg-open')
        opener.write_text('#!/bin/sh\nexit 0\n')
        opener.chmod(0o755)
        launchctl = self.root / 'launchctl'
        launchctl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/jobs"\n'
                             'if [ "$1" = bootstrap ] && [ -f "$HOME/fail-bootstrap" ]; then exit 5; fi\n')
        launchctl.chmod(0o755)
        self.env.update(PATH=str(self.root) + os.pathsep + self.env['PATH'],
                        CLAUDE_CONFIG_DIR=str(self.root / 'claude store'))
        return self.root / 'Library/LaunchAgents'

    def test_manual_desktop_sync(self):
        self.sync_tools()
        (self.home / 'config.env').write_text('RELAYBOT_HANDOFF_AUTO_SYNC=0\n')
        for agent in ('codex', 'claude'):
            run = self.finish(self.launch('app' if agent == 'codex' else 'claude'), 'done')
            sid = self.payload['session_id']
            self.sync_command(agent, '/sync', run, success=False)
            proc = self.handoff(agent, run, self.work)
            out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, out + err)
            self.assertFalse((self.root / 'jobs').exists())
            handoff = json.loads((run / 'handoff/state.json').read_text())
            at = handoff['at']
            turn_files = ('last.md', 'status.json', 'notified.jsonl', 'pause', 'session')
            turn = [(run / f).read_bytes() for f in turn_files]
            store = Path(handoff['transcripts'])
            path = (store / '2026/01/01' / ('rollout-2026-01-01-' + sid + '.jsonl') if agent == 'codex'
                    else store / '-project' / (sid + '.jsonl'))
            path.parent.mkdir(parents=True)

            def append(t, row):
                row['timestamp'] = datetime.fromtimestamp(at + t, timezone.utc).isoformat()
                with path.open('a') as f:
                    print(json.dumps(row), file=f)

            def snapshot(status, expected):
                self.sync_command(agent, '/sync', run)
                body = self.server.calls.pop()[2]
                self.assertEqual((body['event'], body['sync_status'], body['session_id']),
                                 ('handoff_sync', status, sid))
                self.assertEqual(body['handoff_at'], at)
                self.assertEqual(body['workdir'], str(self.work))
                self.assertEqual(body['reply_file'], str(run / 'sync.md'))
                self.assertEqual(body['reply'], expected[:8000])
                self.assertEqual(body['reply_truncated'], len(expected) > 8000)
                self.assertEqual((run / 'sync.md').read_text(), expected)
                report = json.loads((run / 'sync-status.json').read_bytes())
                self.assertEqual((report['sync_status'], report['synced_at']), (status, body['synced_at']))

            if agent == 'codex':
                def message(text, final):
                    return dict(type='response_item', payload=dict(type='message', role='assistant',
                                phase='final_answer' if final else 'commentary',
                                content=[dict(type='output_text', text=text)]))
                append(-10, dict(type='session_meta', payload=dict(id=sid)))
            else:
                def message(text, final):
                    return dict(type='assistant', sessionId=sid, message=dict(role='assistant',
                                stop_reason='end_turn' if final else 'tool_use',
                                content=[dict(type='thinking', thinking='hidden'), dict(type='text', text=text)]))

            append(-4, message('old answer', True))
            snapshot('no_progress', 'No new progress since handoff.')
            if agent == 'codex':
                append(.1, dict(type='event_msg', payload=dict(type='task_started')))
                append(.2, message('first fix', True))
                snapshot('running', 'first fix')  # final text arrived before the turn completed
                append(.3, dict(type='event_msg', payload=dict(type='task_complete', last_agent_message='first fix')))
                append(.4, dict(type='event_msg', payload=dict(type='task_started')))
            else:
                append(.1, dict(type='user', sessionId=sid))
                append(.2, message('first fix', True))
                append(.4, dict(type='user', sessionId=sid))
            append(1, message('checking tests', False))
            snapshot('running', 'first fix\n\nchecking tests')
            if agent == 'codex':
                append(2, dict(type='response_item', payload=dict(type='function_call_output', output='private log')))
            else:
                append(2, dict(message('other session', True), sessionId='unrelated'))
                append(2, dict(message('child message', True), isSidechain=True))
            final = 'verified ' + '文' * 8100
            append(3, message(final, True))
            if agent == 'codex':
                append(4, dict(type='event_msg', payload=dict(type='task_complete', last_agent_message=final)))
            with path.open('ab') as f:
                f.write(b'{"type":')
            transcript = path.read_bytes()
            self.env['RELAYBOT_HOME'] = str(self.root / 'other installation')
            snapshot('done', 'first fix\n\n' + final)
            self.env['RELAYBOT_HOME'] = str(self.home)
            self.assertEqual(path.read_bytes(), transcript)
            self.assertEqual([(run / f).read_bytes() for f in turn_files], turn)
            path.unlink()
            snapshot('unavailable', 'Could not identify a unique local transcript for the handed-off session.')

    def test_sync_requires_owned_run_and_route(self):
        agents = self.sync_tools()
        run = self.finish(self.launch('app'), 'done')
        alias = run.with_name('codex-run-alias')
        alias.symlink_to(run)
        self.sync_command('codex', '/auto-sync', alias, self.work, success=False)
        (run / 'origin.json').unlink()  # A pre-upgrade run can still open on desktop.
        self.sync_command('codex', '/handoff', run, self.work)
        for args in [('/auto-sync', run, self.work), ('/sync', run)]:
            self.assertIn('original bot', self.sync_command('codex', *args, success=False))
        self.assertEqual(self.server.calls, [])
        self.assertFalse(agents.exists())
        self.sync_command('codex', '/sync', run, '--bot', '../other', success=False)
        self.assertFalse((run / 'origin.json').exists())
        self.sync_command('codex', '/sync', run, '--bot', 'test')
        self.assertEqual(self.server.calls.pop()[2]['event'], 'handoff_sync')
        self.sync_command('codex', '/sync', run, '--bot', 'other', success=False)
        self.assertEqual(json.loads((run / 'origin.json').read_bytes())['bot'], 'test')
        self.assertEqual(self.server.calls, [])

    def test_handoff_job_lifecycle(self):
        agents = self.sync_tools()
        config = self.home / 'config.env'
        run = self.finish(self.launch('claude'), 'done')

        def auto(*choice, **kwargs):
            return self.sync_command('claude', '/auto-sync', run, self.work, *choice, **kwargs)

        def open_desktop(**cfg):
            proc = self.handoff('claude', run, self.work, **cfg)
            out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode == 0, not cfg.get('desktop_exit'), out + err)

        def job():
            path, = agents.glob('*.plist')
            spec = plistlib.loads(path.read_bytes())
            self.assertTrue(spec['RunAtLoad'])
            self.assertIn('StartCalendarInterval', spec)
            self.assertNotIn('synthetic-test-value', str(spec))
            return spec

        def fire(spec):
            env = dict(spec['EnvironmentVariables'], PATH=self.env['PATH'])
            subprocess.run(spec['ProgramArguments'], env=env, check=True, capture_output=True, timeout=10)

        auto('invalid', success=False)
        self.assertFalse(agents.exists())
        open_desktop()
        old = job()
        state = json.loads((run / 'handoff/state.json').read_bytes())
        self.assertEqual(state['due'] - state['at'], 12 * 3600)
        fire(old)  # RunAtLoad before the deadline
        self.assertEqual(self.server.calls, [])
        auto('on')
        open_desktop(desktop_exit=1)
        self.assertEqual(job(), old)
        open_desktop()
        new = job()
        self.assertNotEqual(new['Label'], old['Label'])
        self.assertIn('bootout gui/' + str(os.getuid()) + '/' + old['Label'], (self.root / 'jobs').read_text())
        fire(old)
        self.assertEqual(job(), new)
        auto('off')
        self.assertEqual(list(agents.glob('*.plist')), [])
        fire(new)
        self.assertEqual(self.server.calls, [])
        open_desktop()  # off remains off
        self.assertEqual(list(agents.glob('*.plist')), [])

        # Enable after an elapsed handoff; simulate launchd's clean environment and concurrent wakes.
        config.write_text('RELAYBOT_HANDOFF_SYNC_HOURS=0.000001\n')
        (self.root / 'fail-bootstrap').touch()
        auto('on', success=False)
        self.assertEqual(list(agents.glob('*.plist')), [])
        (self.root / 'fail-bootstrap').unlink()
        auto('on')
        current = job()
        env = dict(current['EnvironmentVariables'], PATH=self.env['PATH'])
        workers = [subprocess.Popen(current['ProgramArguments'], env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE) for _ in range(2)]
        for worker in workers:
            out, err = worker.communicate(timeout=5)
            self.assertEqual(worker.returncode, 0, out + err)
        self.assertEqual([(code, body['event'], body['sync_status']) for _, code, body in self.server.calls],
                         [(200, 'handoff_sync', 'unavailable')])
        self.assertEqual(list(agents.glob('*.plist')), [])
        auto('on')
        self.assertEqual(list(agents.glob('*.plist')), [])
        self.sync_command('codex', '/sync', run, success=False)

    def test_auto_sync_rearms_after_failed_delivery(self):
        agents = self.sync_tools()
        self.env['RELAYBOT_HANDOFF_SYNC_HOURS'] = '0.000001'
        run = self.finish(self.launch('app'), 'done')
        self.sync_command('codex', '/handoff', run, self.work)
        state_path = run / 'handoff/state.json'

        def fire_job():
            path, = agents.glob('*.plist')
            args = plistlib.loads(path.read_bytes())['ProgramArguments']
            return subprocess.run(args, env=self.env, capture_output=True, text=True, timeout=10)

        outbox = self.home / 'outbox.jsonl'
        self.endpoint('disconnect')
        ordinary = subprocess.run([BIN / 'codex-notify', 'test', 'test', run, self.work],
                                  env=self.env, capture_output=True, timeout=10)
        self.assertEqual(ordinary.returncode, 0, ordinary.stderr)
        queued = outbox.read_bytes()
        self.assertEqual(json.loads(queued)['event'], 'test')
        failed = fire_job()
        self.assertNotEqual(failed.returncode, 0, failed.stdout)
        state = json.loads(state_path.read_bytes())
        self.assertFalse(state['fired'])
        self.assertNotIn('job', state)
        self.assertEqual(list(agents.glob('*.plist')), [])

        self.endpoint(503)
        notify = subprocess.run([BIN / 'codex-notify', '--handoff-sync', 'test', run, self.work],
                                env=self.env, capture_output=True, timeout=10)
        self.assertNotEqual(notify.returncode, 0, notify.stdout)
        self.endpoint(200)
        self.sync_command('codex', '/auto-sync', run, self.work, 'on')
        retry = fire_job()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue(json.loads(state_path.read_bytes())['fired'])
        self.assertEqual(outbox.read_bytes(), queued)
        self.assertEqual([(code, body['event']) for _, code, body in self.server.calls],
                         [(503, 'handoff_sync'), (200, 'handoff_sync')])

    def test_auto_sync_global_switch_and_run_preference(self):
        agents = self.sync_tools()
        config = self.home / 'config.env'
        auto_sync = 'RELAYBOT_HANDOFF_AUTO_SYNC'
        short_delay = 'RELAYBOT_HANDOFF_SYNC_HOURS=0.000001\n'
        config.write_text(short_delay + auto_sync + '=0\n')
        run = self.finish(self.launch('app'), 'done')
        handoff = ('/handoff', run, self.work)
        toggle = ('/auto-sync', run, self.work)

        self.sync_command('codex', *handoff)
        self.assertIn('disabled globally', self.sync_command('codex', *toggle, 'on'))
        self.assertFalse(agents.exists())
        config.write_text(short_delay + auto_sync + '=1\n')
        self.sync_command('codex', *toggle, 'off')
        self.sync_command('codex', *handoff)
        self.assertFalse(agents.exists())

        # A due job must check the current config even with a clean launchd environment.
        self.sync_command('codex', *toggle, 'on')
        path, = agents.glob('*.plist')
        spec = plistlib.loads(path.read_bytes())
        config.write_text(short_delay + auto_sync + '="0"\n')
        env = dict(spec['EnvironmentVariables'], PATH=self.env['PATH'])
        subprocess.run(spec['ProgramArguments'], env=env, check=True, capture_output=True, timeout=10)
        self.assertFalse(path.exists())
        self.assertEqual(self.server.calls, [])
        self.assertNotIn('job', json.loads((run / 'handoff/state.json').read_bytes()))

        # Explicit environment settings take precedence for this handoff and its worker.
        self.env[auto_sync] = '1'
        self.sync_command('codex', *handoff)
        path, = agents.glob('*.plist')
        spec = plistlib.loads(path.read_bytes())
        env = dict(spec['EnvironmentVariables'], PATH=self.env['PATH'])
        subprocess.run(spec['ProgramArguments'], env=env, check=True, capture_output=True, timeout=10)
        self.assertEqual([c[2]['event'] for c in self.server.calls], ['handoff_sync'])
        self.assertFalse(path.exists())

        config.write_text(auto_sync + '=1\n')
        self.env[auto_sync] = '0'
        self.sync_command('codex', *handoff)
        self.assertEqual(list(agents.glob('*.plist')), [])

    def permission_choice(self, run, turn, choice, bot='test', cwd=None, task=None, detach=False):
        return subprocess.Popen([BIN / 'claude-run', *(['--detach'] if detach else []), bot, cwd or self.work,
                                 task or run / 'task.md', '--permission-choice', turn, choice], env=dict(self.env, FIXTURE=json.dumps({'reply': DONE})),
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_permission_choice_yes(self):
        config = self.home / 'config.env'
        config.write_bytes(b'# keep this line\r\nRELAYBOT_CLAUDE_SKIP_PERMISSIONS=\r\n# last comment')
        run = self.finish(self.launch('claude', case='permission'), 'needs_auth')
        turn = self.payload['permission_question_turn']
        sid = self.payload['session_id']
        self.assertEqual(self.payload['pause_kind'], 'tool_approval')
        self.reject(self.permission_choice(run, turn, 'yes'))  # no outstanding question yet
        self.assertEqual(self.permission_choice(run, turn, 'ask').communicate()[0].strip(), 'ask')
        self.reject(self.permission_choice(run, turn, 'yes', bot='other'))
        self.reject(self.permission_choice(run, turn, 'yes', cwd=self.root))
        follow = run / 'followup.md'
        follow.write_text('Yes, skip future permission prompts and continue.')
        self.finish(self.permission_choice(run, turn, 'yes', task=follow), 'done')
        self.assertEqual(self.records()[-1], dict(input=follow.read_text(), resume=sid, skip_permissions=True,
                                                  cwd=str(self.work)))
        self.assertEqual(config.read_bytes(), b'# keep this line\r\nRELAYBOT_CLAUDE_SKIP_PERMISSIONS=1\r\n# last comment')
        self.reject(self.permission_choice(run, turn, 'yes', task=follow))
        self.assertEqual(len(self.records()), 2)
        self.finish(self.launch('claude'), 'done')
        self.assertTrue(self.records()[-1]['skip_permissions'])

    def test_detach_permission_choice(self):
        (self.home / 'config.env').write_text('RELAYBOT_CLAUDE_SKIP_PERMISSIONS=\n')
        run = self.finish(self.launch('claude', case='permission'), 'needs_auth')
        turn = self.payload['permission_question_turn']
        sid = self.payload['session_id']
        self.assertEqual(self.permission_choice(run, turn, 'ask').communicate()[0].strip(), 'ask')
        follow = run / 'followup.md'
        follow.write_text('Yes, skip future permission prompts and continue.')
        proc = self.permission_choice(run, turn, 'yes', task=follow, detach=True)
        out, err = proc.communicate(timeout=5)
        self.assertEqual((proc.returncode, out), (0, f'started run_dir={run}\n'), err)
        self.wait_for(lambda: self.server.calls, 'the webhook event')
        self.assertEqual([c[2]['event'] for c in self.server.calls], ['done'])
        self.assertEqual(self.records()[-1], dict(input=follow.read_text(), resume=sid, skip_permissions=True, cwd=str(self.work)))

    def test_permission_choice_no_and_concurrent_questions(self):
        a = self.finish(self.launch('claude', case='permission'), 'needs_auth')
        first = self.payload['permission_question_turn']
        b = self.finish(self.launch('claude', case='permission'), 'needs_auth')
        second = self.payload['permission_question_turn']
        self.assertFalse(self.records()[-1]['skip_permissions'])
        questions = [(a, first), (b, second)]
        claims = [self.permission_choice(run, turn, 'ask') for run, turn in questions]
        results = [p.communicate()[0].strip() for p in claims]
        self.assertCountEqual(results, ['ask', 'skip'])
        run, turn = questions[results.index('ask')]
        self.assertEqual(self.permission_choice(run, turn, 'ask').communicate()[0].strip(), 'skip')
        reply = self.permission_choice(run, turn, 'no')
        out, err = reply.communicate(timeout=10)
        self.assertEqual(reply.returncode, 0, out + err)
        self.assertEqual(len(self.records()), 2)
        self.finish(self.launch('claude', case='permission'), 'needs_auth')
        self.assertFalse(self.records()[-1]['skip_permissions'])
        self.assertNotIn('permission_question_turn', self.payload)
        self.assertEqual((self.home / 'config.env').read_text(), 'RELAYBOT_CLAUDE_SKIP_PERMISSIONS=0\n')

    def test_permission_offer_exclusions(self):
        for cfg in [dict(case='question'), dict(case='denied'), dict(case='permission', permission_mode='bypassPermissions'),
                    dict(case='permission', request_fields={'matched_ask_rule': {'source': 'policySettings'}}),
                    dict(case='permission', request_fields={'suppress_always_allow_rule': True}),
                    dict(error='authentication_failed', is_error=True, rc=1)]:
            with self.subTest(cfg=cfg):
                self.finish(self.launch('claude', **cfg), 'needs_auth')
                self.assertIn('pause_kind', self.payload)
                self.assertNotIn('permission_question_turn', self.payload)
        self.env['RELAYBOT_CLAUDE_SKIP_PERMISSIONS'] = '0'
        self.finish(self.launch('claude', case='permission'), 'needs_auth')
        self.assertNotIn('permission_question_turn', self.payload)

    def test_codex_local_permissions(self):
        run = self.finish(self.launch('app'), 'done')
        self.finish(self.launch('app', task=run / 'task.md', resume=True), 'done')
        requests = [r['params'] for r in self.records() if r.get('method') in ('thread/start', 'thread/resume')]
        self.assertEqual(len(requests), 2)
        for params in requests:
            self.assertNotIn('sandbox', params)
            self.assertNotIn('approvalPolicy', params)
        self.env['RELAYBOT_SANDBOX'] = 'read-only'
        self.finish(self.launch('app'), 'done')
        params = [r['params'] for r in self.records() if r.get('method') == 'thread/start'][-1]
        self.assertEqual(params['sandbox'], 'read-only')
        self.assertNotIn('approvalPolicy', params)
        run = self.finish(self.launch('exec'), 'done')
        self.finish(self.launch('exec', task=run / 'task.md', resume=True), 'done')
        exec_calls = [r['argv'] for r in self.records() if 'exec' in r.get('argv', [])]
        self.assertEqual(len(exec_calls), 2)
        for args in exec_calls:
            self.assertIn('sandbox_mode=read-only', args)

    def test_permission_offer_after_stale_turn(self):
        old = self.finish(self.launch('claude', case='permission'), 'needs_auth')
        turn = self.payload['permission_question_turn']
        self.assertEqual(self.permission_choice(old, turn, 'ask').communicate()[0].strip(), 'ask')
        other = self.finish(self.launch('claude', case='permission'), 'needs_auth')
        current = self.payload['permission_question_turn']
        self.assertFalse(self.records()[-1]['skip_permissions'])
        self.assertEqual(self.permission_choice(other, current, 'ask').communicate()[0].strip(), 'skip')
        self.finish(self.launch('claude', task=old / 'task.md', resume=True), 'done')
        self.reject(self.permission_choice(old, turn, 'yes'))
        self.assertEqual(self.permission_choice(other, current, 'ask').communicate()[0].strip(), 'ask')

    def test_claude_results(self):
        for cfg, status, rc in [
            (dict(reply=AUTH), 'done', 0),  # a natural-language question is still a final reply
            (dict(case='denied'), 'needs_auth', 0),
            (dict(error='authentication_failed', is_error=True, rc=1), 'needs_auth', 0),
            (dict(subtype='error_during_execution', is_error=True), 'failed', 1),
            (dict(is_error=True), 'failed', 1),
            (dict(reply=None), 'failed', 1),
            (dict(case='eof'), 'failed', 1),
            (dict(case='eof', rc=97), 'failed', 97),  # no Codex fallback
            (dict(case='broken'), 'failed', 1),
        ]:
            with self.subTest(cfg=cfg):
                self.finish(self.launch('claude', **cfg), status, rc)
                self.assertEqual(self.payload['exit_code'], rc)
                self.assertNotIn('codex resume', self.message)
        self.env['RELAYBOT_MAX_SECONDS'] = '0.4'
        self.finish(self.launch('claude', case='hang'), 'failed', 1)
        self.assertIn('RELAYBOT_MAX_SECONDS', self.message)
        self.env['RELAYBOT_CLAUDE_BIN'] = str(self.root / 'missing')
        self.finish(self.launch('claude'), 'failed', 1)
        self.assertIsNone(self.payload['session_id'])

    def test_claude_discovery_and_delivery(self):
        stub = self.env.pop('RELAYBOT_CLAUDE_BIN')
        local = self.root / '.local/bin/claude'
        local.parent.mkdir(parents=True)
        local.symlink_to(stub)
        # Test discovery with no system Claude on PATH. Pin the stub before launching.
        import shutil
        path = self.root / 'path'
        path.mkdir()
        for name in ('bash', 'dirname'):
            (path / name).symlink_to(shutil.which(name))
        argv = [BIN / 'claude-run', '--print-claude-bin']
        found = subprocess.check_output(argv, env=dict(self.env, PATH=str(path)), text=True).strip()
        self.assertEqual(found, str(local))
        self.env['RELAYBOT_CLAUDE_BIN'] = found
        self.env['RELAYBOT_MODEL'] = 'codex-only-test-model'
        self.endpoint(307)
        run = self.finish(self.launch('claude', work='-'), 'done', delivered=False)
        self.assertEqual(self.transport_calls, [('POST', 307)])
        self.assertEqual(self.records()[0]['cwd'], self.env['RELAYBOT_DEFAULT_WORKDIR'])
        queued = json.loads((self.home / 'outbox.jsonl').read_text())
        self.assertEqual(queued['run_id'], run.name)
        self.assertEqual(queued['reply'], DONE)
        self.assertEqual(len(self.records()), 1)
        (self.home / 'config.env').write_text('RELAYBOT_CLAUDE_BIN=' + stub + '\n')
        del self.env['RELAYBOT_CLAUDE_BIN']
        self.assertEqual(subprocess.check_output(argv, env=self.env, text=True).strip(), stub)
        self.env['RELAYBOT_CLAUDE_BIN'] = str(local)
        self.assertEqual(subprocess.check_output(argv, env=self.env, text=True).strip(), str(local))

    def test_setup_checks_both_clis_and_one_shared_webhook(self):
        (self.home / 'config.env').write_text('RELAYBOT_EXTRA_PATH=' + str(STUB.parent) + '\n')
        codex_ok = (0, 'Logged in using ChatGPT')
        codex_out = (1, 'Not logged in')
        claude_ok = (0, dict(loggedIn=True, authMethod='oauth_token', email='private-fixture@example.invalid'))
        claude_out = (1, dict(loggedIn=False))
        for codex, claude, results in [
            (codex_ok, claude_ok, ('Codex signed in', 'Claude Code signed in')),
            (None, claude_ok, ('Codex unavailable', 'Claude Code signed in')),
            (codex_ok, None, ('Codex signed in', 'Claude Code unavailable')),
            (codex_out, claude_ok, ('Codex signed out', 'Claude Code signed in')),
            (codex_ok, claude_out, ('Codex signed in', 'Claude Code signed out')),
            (codex_ok, (0, dict(authMethod='oauth_token')), ('Codex signed in', 'Claude Code signed in')),
            (codex_ok, (0, dict(authMethod='none')), ('Codex signed in', 'Claude Code signed out')),
            (codex_ok, (0, dict(loggedIn=False, authMethod='api_key')), ('Codex signed in', 'Claude Code signed out')),
            ((0, 'unexpected output'), (1, dict(authMethod='api_key')), ('Codex login unverified', 'Claude Code login unverified')),
            (codex_ok, (0, {}), ('Codex signed in', 'Claude Code login unverified')),
            ((1, 'private-fixture error'), (1, {}), ('Codex login unverified', 'Claude Code login unverified')),
        ]:
            with self.subTest(results=results):
                env = dict(self.env, FIXTURE=json.dumps(dict(codex_status=codex, claude_status=claude)))
                missing = str(self.root / 'missing')
                env['RELAYBOT_CODEX_BIN'] = 'fake-codex' if codex else missing
                env['RELAYBOT_CLAUDE_BIN'] = 'fake-claude' if claude else missing
                proc = subprocess.run([BIN / 'relaybot-doctor', '--webhook-test', 'test'], env=env,
                                      capture_output=True, text=True, timeout=20)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                for status in results:
                    self.assertIn(status, proc.stdout)
                self.assertNotIn('private-fixture', proc.stdout + proc.stderr)
                self.assertNotIn('synthetic-test-value', proc.stdout + proc.stderr)
                self.assertIn('sent 200', proc.stdout)
                self.assertEqual([c[2]['event'] for c in self.server.calls], ['test'])
                self.server.calls.clear()
                expected = []
                if codex:
                    expected.append(['login', 'status'])
                if claude:
                    expected.append(['auth', 'status', '--json'])
                self.assertCountEqual([r['argv'] for r in self.records()], expected)
                self.trace.write_text('')

        self.endpoint(503)
        env = dict(self.env, FIXTURE=json.dumps(dict(codex_status=codex_ok, claude_status=claude_ok)))
        proc = subprocess.run([BIN / 'relaybot-doctor', '--webhook-test', 'test'], env=env,
                              capture_output=True, text=True, timeout=20)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('queued: HTTP 503', proc.stdout)
        self.assertEqual([c[2]['event'] for c in self.server.calls], ['test'])

    def test_prompt_is_task_verbatim(self):
        for backend in ('exec', 'app'):
            self.trace.write_text('')
            run = self.finish(self.launch(backend), 'done')
            self.assertEqual([r['input'] for r in self.records() if 'turn' in r], ['snapshot me'])
            self.assertEqual((run / 'prompt.md').read_text(), 'snapshot me')
            argv = ' '.join(' '.join(r['argv']) for r in self.records() if 'argv' in r)
            self.assertNotIn('hooks', argv)

    def test_exact_resume_and_fresh_output(self):
        for backend, fallback in [('exec', False), ('app', False), ('app', True)]:
            a = self.finish(self.launch(backend, sid='session-a'), 'done')
            self.finish(self.launch(backend, sid='session-b'), 'done')
            follow = a / 'followup.md'
            follow.write_text('second turn')
            self.trace.write_text('')
            self.finish(self.launch(backend, task=follow, resume=True, reply=None, fallback=fallback), 'failed', 1)
            self.assertFalse((a / 'last.md').exists())
            self.assertTrue(any(p.read_text() == DONE for p in a.rglob('*.md')))
            self.assertEqual([r['turn'] for r in self.records() if 'turn' in r], ['session-a'])
            self.assertNotIn(DONE.splitlines()[0], self.message)
            self.finish(self.launch(backend, task=follow, resume=True, reply=AUTH), 'done')
            self.assertEqual((a / 'last.md').read_text(), AUTH)
            # A changed session never silently resumes another conversation.
            (a / 'session').write_text('unknown\n')
            self.trace.write_text('')
            err = self.reject(self.launch(backend, task=follow, resume=True))
            self.assertIn('session changed', err)
            self.assertEqual(self.server.calls, [])
            self.assertEqual(self.records(), [])
            # Unbound (legacy) runs still try the saved ID; an unknown thread fails to resume.
            (a / 'binding.json').unlink()
            self.finish(self.launch(backend, task=follow, resume=True), 'failed', 7 if backend == 'exec' else 1)
            self.assertEqual(self.payload['failure_kind'], 'crash' if backend == 'exec' else 'resume_failed')
            for content in ('  \n', None):
                if content is None:
                    (a / 'session').unlink()
                else:
                    (a / 'session').write_text(content)
                self.trace.write_text('')
                self.reject(self.launch(backend, task=follow, resume=True))
                self.assertEqual(self.records(), [])

    def test_inputs_and_permissions(self):
        run = self.finish(self.launch(), 'done')
        self.assertEqual(run.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.work / 'source.txt').stat().st_mode & 0o777, 0o644)
        self.assertIn('snapshot me', (run / 'prompt.md').read_text())
        run.chmod(0o755)
        follow = run / 'followup.md'
        for resume, task in [(False, self.root / 'missing'), (False, self.work), (True, follow)]:
            self.trace.write_text('')
            before = [(run / n).read_bytes() for n in ('session', 'pause', 'last.md')]
            self.reject(self.launch(task=task, resume=resume))
            self.assertEqual(self.records(), [])
            self.assertEqual(before, [(run / n).read_bytes() for n in ('session', 'pause', 'last.md')])
        follow.write_text('continue')
        follow.chmod(0)
        if not os.access(follow, os.R_OK):
            self.reject(self.launch(task=follow, resume=True))
            self.assertEqual(self.records(), [])
        follow.chmod(0o600)
        self.finish(self.launch(task=follow, resume=True), 'done')
        self.assertEqual(run.stat().st_mode & 0o777, 0o700)
        self.root.chmod(0o755)
        self.reject(self.launch(task=self.task, resume=True))
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o755)
        del self.env['RELAYBOT_RUN_ROOT']
        run = self.finish(self.launch(), 'done')
        import shutil
        self.addCleanup(shutil.rmtree, run)
        self.assertEqual(run.stat().st_mode & 0o777, 0o700)

    def test_legacy_resume(self):
        run = Path(self.env['RELAYBOT_RUN_ROOT']) / 'codex-run-20260101-120000'
        run.mkdir(mode=0o755, parents=True)
        for name, text in {'task.md': 'original', 'prompt.md': 'old prompt', 'pause': 'p123',
                           'session': 'legacy-id', 'last.md': DONE, 'followup.md': 'approved'}.items():
            (run / name).write_text(text)
        (run / 'log.txt').write_text('session id: earlier-log-header\n')
        self.assertIn('/repair-route', self.reject(self.launch(task=run / 'followup.md', resume=True)))
        self.sync_command('codex', '/repair-route', run, '--from', '-', '--to', 'test')
        self.finish(self.launch(task=run / 'followup.md', resume=True, reply=AUTH), 'done')
        self.assertEqual(run.stat().st_mode & 0o777, 0o700)
        self.assertEqual((run / 'session').read_text(), 'legacy-id')
        self.assertEqual((run / 'last.md').read_text(), AUTH)

    def test_snapshot_read_failure(self):
        run = self.finish(self.launch(), 'done')
        follow = run / 'followup.md'
        follow.write_text('input exists at preflight')
        # Inject a read error after the first bytes of a regular file.
        cat = self.root / 'cat'
        cat.write_text('#!/bin/sh\nif [ "$1" = "$FAIL_INPUT" ]; then echo partial; exit 1; fi\nexec /bin/cat "$@"\n')
        cat.chmod(0o755)
        self.env.update(PATH=str(self.root) + ':' + self.env['PATH'], FAIL_INPUT=str(follow))
        self.trace.write_text('')
        before = [(run / n).read_bytes() for n in ('pause', 'last.md', 'session', 'exit')]
        self.reject(self.launch(task=follow, resume=True))
        self.assertEqual(self.records(), [])
        self.assertEqual(before, [(run / n).read_bytes() for n in ('pause', 'last.md', 'session', 'exit')])

    def test_only_current_final_answer(self):
        for cfg in (dict(reply=DONE, phase='commentary'), dict(reply=DONE, reply_turn='previous')):
            run = self.finish(self.launch('app', **cfg), 'failed', 1)
            self.assertFalse((run / 'last.md').exists())
            self.assertEqual(self.payload['failure_kind'], 'no_reply')
        # Messages after the final answer (commentary or unphased) never replace it.
        for later in ([['status line', None]], [['more commentary', 'commentary']],
                      [['status line', None], ['note', 'commentary']]):
            with self.subTest(later=later):
                run = self.finish(self.launch('app', phase='final_answer', later=later), 'done')
                self.assertEqual((self.payload['reply'], (run / 'last.md').read_text()), (DONE, DONE))
        # Commentary is kept as partial text, not sent as the reply.
        run = self.finish(self.launch('app', reply='looking around', phase='commentary'), 'failed', 1)
        self.assertEqual((self.payload['reply'], self.payload['partial_reply']), ('', 'looking around'))
        self.assertEqual(Path(self.payload['partial_reply_file']).read_text(), 'looking around')
        # Servers that send no phases keep their last message as the reply.
        self.finish(self.launch('app', later=[['last unphased', None]]), 'done')
        self.assertEqual(self.payload['reply'], 'last unphased')

    def test_turn_records(self):
        crlf = 'line one\r\nline two\r\n'
        for backend in ('exec', 'app', 'claude'):
            with self.subTest(backend=backend):
                self.task.write_bytes(b'task\r\nwith CRLF\r\n')
                run = self.finish(self.launch(backend, reply=crlf), 'done')
                first = dict(self.payload)
                self.assertEqual(first['turn_seq'], 1)
                self.assertRegex(first['turn_id'], r'^turn-')
                self.assertEqual(first['event_id'], f"{run.name}/{first['turn_id']}")
                self.assertEqual((first['outcome'], first['failure_kind']), ('done', None))
                self.assertEqual(first['reply'], crlf)
                first_file = Path(first['turn_reply_file'])
                self.assertEqual(first_file, run / first['turn_id'] / 'last.md')
                self.assertEqual(first_file.read_bytes(), crlf.encode())
                self.assertEqual((run / 'last.md').read_bytes(), crlf.encode())
                self.assertEqual(first_file.stat().st_mode & 0o222, 0)
                self.assertEqual((run / 'prompt.md').read_bytes(), b'task\r\nwith CRLF\r\n')
                inputs = [r['input'] for r in self.records() if 'input' in r]
                self.assertEqual(inputs[-1], 'task\r\nwith CRLF\r\n')
                status = json.loads((run / 'status.json').read_text())
                self.assertEqual((status['turn_id'], status['turn_seq'], status['outcome']), (first['turn_id'], 1, 'done'))
                follow = run / 'followup.md'
                follow.write_text('next')
                self.finish(self.launch(backend, task=follow, resume=True, reply='second'), 'done')
                self.assertEqual(self.payload['turn_seq'], 2)
                self.assertNotEqual(self.payload['turn_id'], first['turn_id'])
                self.assertEqual(first_file.read_bytes(), crlf.encode())  # not overwritten
                self.assertEqual((run / 'last.md').read_text(), 'second')
                self.assertEqual(Path(self.payload['turn_reply_file']).read_text(), 'second')

    def stop_when(self, proc, gate):
        for _ in range(250):
            if gate.exists() or proc.poll() is not None:
                break
            time.sleep(0.02)
        self.assertTrue(gate.exists())
        time.sleep(0.5)  # let the runner read the progress message
        proc.send_signal(signal.SIGTERM)

    def test_stops_and_failure_kinds(self):
        # A turn stopped from outside is interrupted, not failed, and keeps its partial text.
        run = self.finish(self.launch('app', reply=None, progress='half done', turn_status='interrupted'), 'failed', 1)
        self.assertEqual((self.payload['outcome'], self.payload['failure_kind']), ('interrupted', None))
        self.assertEqual(self.payload['partial_reply'], 'half done')
        status = json.loads((run / 'status.json').read_text())
        self.assertEqual((status['outcome'], status['partial_reply_file']), ('interrupted', self.payload['partial_reply_file']))
        for backend, cfg in [('app', dict(progress='half done')), ('claude', dict(case='slow')), ('exec', {})]:
            with self.subTest(backend=backend):
                gate = self.root / 'gate'
                proc = self.launch(backend, hold=str(gate), gate=str(gate), **cfg)
                try:
                    self.stop_when(proc, gate)
                finally:
                    gate.unlink(missing_ok=True)
                run = self.finish(proc, 'failed', 143)
                self.assertEqual((self.payload['outcome'], self.payload['failure_kind']), ('interrupted', None))
                self.assertIn('SIGTERM', self.message)
                self.assertEqual(self.payload['reply'], '')
                if backend == 'exec':  # codex exec streams no partial text
                    self.assertNotIn('partial_reply', self.payload)
                    continue
                partial = 'half done' if backend == 'app' else 'partial progress\r\n'
                self.assertEqual(self.payload['partial_reply'], partial)
                self.assertEqual((run / self.payload['turn_id'] / 'partial.md').read_bytes(), partial.encode())
        for backend, cfg, rc, kind in [
            ('app', dict(turn_status='failed', turn_error={'message': 'sign in', 'codexErrorInfo': 'unauthorized'}), 1, 'auth'),
            ('app', dict(turn_status='failed', turn_error={'codexErrorInfo': {'httpConnectionFailed': {}}}), 1, 'agent_error'),
            ('app', dict(turn_status='failed', turn_error={'codexErrorInfo': 'usageLimitExceeded'}), 1, 'usage_limit'),
            ('app', dict(reply=None), 1, 'no_reply'),
            ('exec', dict(rc=5), 5, 'crash'),
            ('claude', dict(is_error=True), 1, 'agent_error'),
            ('claude', dict(case='broken'), 1, 'crash'),
        ]:
            with self.subTest(backend=backend, cfg=cfg):
                run = self.finish(self.launch(backend, **cfg), 'failed', rc)
                self.assertEqual((self.payload['outcome'], self.payload['failure_kind']), ('failed', kind))
                self.assertEqual(json.loads((run / 'status.json').read_text())['failure_kind'], kind)
        self.env['RELAYBOT_MAX_SECONDS'] = '0.4'
        self.finish(self.launch('claude', case='hang'), 'failed', 1)
        self.assertEqual(self.payload['failure_kind'], 'timeout')
        del self.env['RELAYBOT_MAX_SECONDS']
        for backend in ('exec', 'claude'):
            key = 'RELAYBOT_CLAUDE_BIN' if backend == 'claude' else 'RELAYBOT_CODEX_BIN'
            saved, self.env[key] = self.env[key], str(self.root / 'missing')
            self.finish(self.launch(backend), 'failed', (126, 127) if backend == 'exec' else 1)  # bash 3.2 / 5
            self.assertEqual(self.payload['failure_kind'], 'cli_missing')
            self.env[key] = saved
        run = self.finish(self.launch('claude'), 'done')
        follow = run / 'followup.md'
        follow.write_text('more')
        self.finish(self.launch('claude', task=follow, resume=True, result_sid='bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb'), 'failed', 1)
        self.assertEqual(self.payload['failure_kind'], 'resume_mismatch')

    AGENT = 'a1b2c3d4-0000-4000-8000-111111111111'
    OTHER = 'a1b2c3d4-0000-4000-8000-222222222222'

    def webhook(self, slug='test', **metadata):
        path = self.home / 'webhooks' / (slug + '.json')
        data = json.loads(path.read_bytes())
        data.update(metadata)
        path.write_text(json.dumps(data))
        return path

    def route_command(self, *args, success=True, bind=False):
        cli = ([sys.executable, BIN / 'relaybot_routes.py', '--bind-agent'] if bind
               else [BIN / 'relaybot-doctor'])
        proc = subprocess.run([*cli, *args], env=self.env, capture_output=True, text=True, timeout=10)
        out = proc.stdout + proc.stderr
        self.assertNotIn('synthetic-test-value', out)
        self.assertNotIn('127.0.0.1', out)
        self.assertEqual(proc.returncode == 0, success, out)
        return out.strip()

    def test_identity_setup_and_resolution(self):
        path = self.webhook(bot='🚄 负责人', aliases=['旧名'], custom_metadata=123)
        original = json.loads(path.read_bytes())
        self.assertEqual(self.route_command('--resolve', 'test'), 'test')
        self.assertEqual(self.route_command('--resolve', 'name:🚄 负责人'), 'test')
        self.assertEqual(self.route_command('--resolve', 'name:旧名'), 'test')
        for selector in ('id:' + self.AGENT, 'name:🚄', '旧名', 'name:旧名 ', 'TEST', 'id:broken', '../test'):
            self.route_command('--resolve', selector, success=False)
        self.route_command('test', self.AGENT, bind=True)
        saved = path.read_bytes()
        self.assertEqual(json.loads(saved), dict(original, agent_id=self.AGENT))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.route_command('test', self.AGENT, bind=True)
        self.route_command('test', self.OTHER, bind=True, success=False)
        self.assertEqual(saved, path.read_bytes())
        self.assertEqual(self.route_command('--resolve', 'id:' + self.AGENT.upper()), 'test')
        self.assertIn('test\t' + self.AGENT + '\t🚄 负责人', self.route_command('--list-bots'))
        self.endpoint(200, 'second')
        self.route_command('second', self.AGENT, bind=True, success=False)
        self.webhook('second', aliases=['旧名', '🚄 负责人'])
        self.assertIn('Ambiguous', self.route_command('--resolve', 'name:旧名', success=False))
        self.route_command('--resolve', 'name:🚄 负责人', success=False)
        self.assertEqual(self.route_command('--resolve', 'test'), 'test')
        self.webhook('second', agent_id=self.AGENT.upper())
        self.assertIn('Duplicate', self.route_command('--list-bots', success=False))
        for selector in ('id:' + self.AGENT, 'test', 'second'):
            self.route_command('--resolve', selector, success=False)
        self.assertEqual((self.records(), self.server.calls), ([], []))

    def test_private_linked_webhook_directory(self):
        link = self.home / 'webhooks'
        target = self.root / 'private registrations'
        link.rename(target)
        link.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.route_command('--resolve', 'test'), 'test')
        self.assertIn('test', self.route_command('--list-bots'))
        self.finish(self.launch(bot='test'), 'done')
        self.route_command('test', self.AGENT, bind=True)
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.route_command('--resolve', 'id:' + self.AGENT), 'test')
        self.finish(self.launch('claude', bot='id:' + self.AGENT), 'done')
        target.chmod(0o755)
        self.assertIn('700', self.route_command('--resolve', 'test', success=False))
        self.route_command('test', self.AGENT, bind=True, success=False)
        target.chmod(0o700)
        config = target / 'test.json'
        config.rename(self.root / 'outside.json')
        config.symlink_to(self.root / 'outside.json')
        self.assertIn('600', self.route_command('--resolve', 'test', success=False))
        self.assertEqual(self.server.calls, [])

    def test_invalid_webhook_rejected_before_launch(self):
        dest = self.root / 'unused-workdir'
        path = self.webhook(bot='Example Bot', agent_id=self.AGENT)
        for runner in ['codex-run', 'claude-run', 'all-run']:
            for flags in ([[], ['--detach']] if runner != 'all-run' else [[]]):
                proc = subprocess.run([BIN / runner, *flags, 'grok-bot', dest, self.task],
                                      env=self.env, capture_output=True, text=True, timeout=5)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, '')
                self.assertIn('test\t' + self.AGENT + '\tExample Bot', proc.stderr)
                self.assertNotIn('synthetic-test-value', proc.stderr)
                self.assertNotIn('127.0.0.1', proc.stderr)
        for data in [dict(bot=''), dict(url='invalid-private-address'), dict(key=''),
                     dict(aliases='wrong'), dict(agent_id='bad')]:
            self.endpoint(200)
            self.webhook(**data)
            err = self.reject(self.launch('app', detach=True, branch='unused', work=dest))
            self.assertNotIn('invalid-private-address', err)
            self.assertNotIn('synthetic-test-value', err)
        path.write_text('{"bad":')
        self.reject(self.launch('claude', work=dest))
        self.endpoint(200)
        path.chmod(0o644)
        self.assertIn('600', self.reject(self.launch(work=dest)))
        path.unlink()
        path.symlink_to(self.task)
        self.reject(self.launch(work=dest))
        self.assertFalse(dest.exists())
        self.assertFalse(Path(self.env['RELAYBOT_RUN_ROOT']).exists())
        self.assertFalse((self.home / 'used-agents.json').exists())
        self.assertFalse((self.home / 'outbox.jsonl').exists())
        self.assertEqual((self.records(), self.server.calls), ([], []))

    def test_pinned_origin_and_permission_identity(self):
        self.webhook(bot='Project Bot', agent_id=self.AGENT)
        for backend in ('exec', 'app', 'claude'):
            run = self.finish(self.launch(backend, bot='id:' + self.AGENT), 'done')
            self.assertEqual(json.loads((run / 'origin.json').read_bytes()),
                             dict(home=str(self.home), bot='test', agent_id=self.AGENT, route_version=2))
            task = run / 'followup.md'
            task.write_text('verbatim')
            self.finish(self.launch(backend, task=task, resume=True, bot='name:Project Bot'), 'done')
            self.assertEqual((run / 'prompt.md').read_text(), 'verbatim')
            self.webhook(agent_id=self.OTHER)
            self.reject(self.launch(backend, task=task, resume=True, bot='test', detach=True))
            self.sync_command('codex', '/resend', run, '--force', success=False)
            self.sync_command('codex', '/repair-route', run, '--from', 'test', '--to', 'test', success=False)
            self.assertEqual(self.server.calls, [])
            self.webhook(agent_id=self.AGENT)
        (self.home / 'config.env').write_text('RELAYBOT_CLAUDE_SKIP_PERMISSIONS=\n')
        run = self.finish(self.launch('claude', bot='id:' + self.AGENT, case='permission'), 'needs_auth')
        turn = self.payload['permission_question_turn']
        ask = self.permission_choice(run, turn, 'ask', bot='name:Project Bot')
        self.assertEqual(ask.communicate()[0].strip(), 'ask')
        self.webhook(agent_id=self.OTHER)
        self.reject(self.permission_choice(run, turn, 'yes', bot='test'))
        self.assertNotIn('=1', (self.home / 'config.env').read_text())
        self.webhook(agent_id=self.AGENT)
        self.finish(self.permission_choice(run, turn, 'yes', bot='id:' + self.AGENT), 'done')

    def test_changed_route_at_delivery(self):
        self.webhook(agent_id=self.AGENT)
        gate = self.root / 'gate'
        run, pid = self.detach(gate, bot='id:' + self.AGENT)
        try:
            self.sync_command('codex', '/repair-route', run, '--from', 'test', '--to', 'test', success=False)
            self.webhook(agent_id=self.OTHER)
        finally:
            gate.unlink()
        self.wait_for(lambda: self.gone(pid), 'worker to stop')
        turn = run / (run / 'pause').read_text().strip()
        self.assertTrue((turn / 'event.json').is_file())
        self.assertEqual(json.loads((turn / 'delivery.json').read_bytes())['last_error'], 'RouteError')
        self.assertEqual((run / 'exit').read_text().strip(), '0')
        self.assertEqual(self.server.calls, [])
        self.assertIn('RouteError', self.route_command('--pending'))
        self.webhook(agent_id=self.AGENT)
        self.sync_command('codex', '/resend', run)
        self.assertEqual(len(self.server.calls), 1)
        self.assertIn('0 pending', self.route_command('--pending'))

    def test_repair_and_pending(self):
        self.endpoint(503)
        run = self.finish(self.launch(), 'done', delivered=False)
        turn = (run / 'pause').read_text().strip()
        origin = run / 'origin.json'
        origin.write_text(json.dumps(dict(bot='missing', home=str(self.home))))
        event = (run / turn / 'event.json').read_bytes()
        self.trace.write_text('')
        self.sync_command('codex', '/resend', run, '--force', success=False)
        self.assertEqual(self.server.calls, [])
        for old, dest in [('wrong', 'test'), ('missing', 'not-configured')]:
            self.sync_command('codex', '/repair-route', run, '--from', old, '--to', dest, success=False)
        self.assertEqual(json.loads(origin.read_bytes())['bot'], 'missing')
        self.webhook(agent_id=self.AGENT)
        self.sync_command('codex', '/repair-route', run, '--from', 'missing', '--to', 'id:' + self.AGENT)
        saved = json.loads(origin.read_bytes())
        self.assertEqual((saved['bot'], saved['repairs'][0]['previous_bot']), ('test', 'missing'))
        self.assertEqual((self.records(), self.server.calls), ([], []))
        self.sync_command('codex', '/resend', run, success=False)
        pending = self.route_command('--pending')
        self.assertEqual(pending.count(turn), 1)
        self.assertIn('attempts=2 HTTP 503', pending)
        self.assertNotIn(DONE, pending)
        self.endpoint(200)
        self.webhook(agent_id=self.AGENT)
        self.sync_command('codex', '/resend', run, turn)
        self.assertIn('0 pending', self.route_command('--pending'))
        self.assertEqual((run / turn / 'event.json').read_bytes(), event)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.server.calls[-1][2]['event_id'], json.loads(event)['event_id'])
        self.server.calls.clear()
        self.finish(self.launch(task=run / 'task.md', resume=True, bot='id:' + self.AGENT), 'done')

    def legacy_delivery_history(self):
        self.endpoint(503)
        run = self.finish(self.launch(), 'done', delivered=False)
        missing = run / self.payload['turn_id'] / 'delivery.json'
        self.endpoint(200)
        self.finish(self.launch(task=run / 'task.md', resume=True), 'done')
        success = run / self.payload['turn_id'] / 'delivery.json'
        (run / 'origin.json').write_text(json.dumps(dict(home=str(self.home), bot='test')))
        # Legacy receipts have second precision. Make the order independent of test speed.
        sent = json.loads(success.read_bytes())['delivered_at']
        missing.write_text(json.dumps(dict(json.loads(missing.read_bytes()), last_attempt_at=sent - 1,
                                           last_error='FileNotFoundError')))
        return run, missing, success

    def test_legacy_delivery_after_missing_slug(self):
        run, missing, success = self.legacy_delivery_history()
        receipts = [p.read_bytes() for p in (missing, success)]
        # An upgrade may already have refused a callback for this run.
        refused = run / 'turn-refused'
        refused.mkdir()
        (refused / 'delivery.json').write_text(json.dumps(dict(turn_id=refused.name, delivered=False,
                                                             last_error='RouteError')))
        self.assertEqual(self.finish(self.launch(task=run / 'task.md', resume=True), 'done'), run)
        self.assertEqual(self.transport_calls, [('POST', 200)])
        self.assertTrue(json.loads((run / 'status.json').read_bytes())['delivery']['delivered'])
        self.assertEqual([p.read_bytes() for p in (missing, success)], receipts)

    def test_legacy_delivery_cannot_restore_removed_slug(self):
        run, _, _ = self.legacy_delivery_history()
        (self.home / 'webhooks/test.json').unlink()
        self.endpoint(200, 'other')
        self.webhook('other', aliases=['test'])
        err = self.reject(self.launch(task=run / 'task.md', resume=True))
        self.assertIn('Saved webhook route unavailable', err)
        self.assertEqual(self.server.calls, [])

    def test_legacy_delivery_must_verify_origin_after_last_missing_attempt(self):
        run, _, success = self.legacy_delivery_history()
        event = success.with_name('event.json')
        original = json.loads(event.read_bytes())
        receipt = json.loads(success.read_bytes())
        sent = receipt['delivered_at']
        # An earlier success cannot clear a more recent or undated missing-file error.
        retry = run / 'turn-retry'
        retry.mkdir()
        record = retry / 'delivery.json'
        for when in (sent + 1, sent, None):
            record.write_text(json.dumps(dict(turn_id=retry.name, delivered=False,
                                              last_error='FileNotFoundError', last_attempt_at=when)))
            self.assertIn('/repair-route', self.reject(self.launch(task=run / 'task.md', resume=True)))
        record.unlink()
        retry.rmdir()
        for change in (dict(bot='other'), dict(failure_kind='resume_mismatch'), dict(run_id='another')):
            event.write_text(json.dumps(dict(original, **change)))
            self.assertIn('/repair-route', self.reject(self.launch(task=run / 'task.md', resume=True)))
        event.write_text(json.dumps(original))
        # A forced retry can fail after a successful delivery and leave delivered=true.
        for change in (dict(bot='other'), dict(delivered_at=None), dict(delivered='true'),
                       dict(delivered_at=sent - 2, last_attempt_at=sent + 1, last_error='HTTP 503')):
            success.write_text(json.dumps(dict(receipt, **change)))
            self.assertIn('/repair-route', self.reject(self.launch(task=run / 'task.md', resume=True)))
        self.assertEqual(self.server.calls, [])

    def test_legacy_slug_reappeared_and_history_only(self):
        self.endpoint(503)
        run = self.finish(self.launch(), 'done', delivered=False)
        turn = run / (run / 'pause').read_text().strip()
        (run / 'origin.json').write_text(json.dumps(dict(home=str(self.home), bot='test')))
        delivery = turn / 'delivery.json'
        delivery.write_text(json.dumps(dict(json.loads(delivery.read_bytes()), last_error='FileNotFoundError')))
        self.endpoint(200)
        self.assertIn('/repair-route', self.sync_command('codex', '/resend', run, '--force', success=False))
        self.assertIn('/repair-route', self.reject(self.launch(task=run / 'task.md', resume=True)))
        self.assertEqual(self.server.calls, [])
        self.sync_command('codex', '/repair-route', run, '--from', 'test', '--to', 'test')
        self.sync_command('codex', '/resend', run)
        self.assertEqual(len(self.server.calls), 1)
        with (self.home / 'outbox.jsonl').open('a') as f:
            print(json.dumps(dict(event_id='old/turn', reply='private-fixture')), file=f)
            print(json.dumps(dict(reply='private-fixture')), file=f)
        result = self.route_command('--pending')
        self.assertIn('0 pending', result)
        self.assertIn('1 unmatched event(s), 1 row(s)', result)
        self.assertNotIn('private-fixture', result)

    def test_repaired_permission_requires_fresh_claim(self):
        self.endpoint(503)
        run = self.finish(self.launch('claude', case='permission'), 'needs_auth', delivered=False)
        turn = self.payload['permission_question_turn']
        self.assertEqual(self.permission_choice(run, turn, 'ask').communicate()[0].strip(), 'ask')
        self.endpoint(200, 'new-bot')
        self.webhook('new-bot', agent_id=self.AGENT)
        (self.home / 'webhooks' / 'test.json').unlink()
        self.sync_command('claude', '/repair-route', run, '--from', 'test', '--to', 'id:' + self.AGENT)
        self.reject(self.permission_choice(run, turn, 'yes', bot='new-bot'))
        self.assertFalse((self.home / 'config.env').exists())
        self.assertEqual(self.permission_choice(run, turn, 'ask', bot='new-bot').communicate()[0].strip(), 'ask')
        self.finish(self.permission_choice(run, turn, 'yes', bot='id:' + self.AGENT), 'done')

    def test_route_repair_guards(self):
        run = self.finish(self.launch(), 'done')
        self.endpoint(200, 'other')
        origin = run / 'origin.json'
        original = json.dumps(dict(home=str(self.home), bot='old-name'))
        origin.write_text(original)
        alias = run.with_name('codex-run-alias')
        alias.symlink_to(run)
        for directory in (run, alias):
            self.sync_command('codex', '/repair-route', directory, '--from', 'old-name',
                              '--to', 'other', success=False)
        self.assertEqual(origin.read_text(), original)
        self.assertEqual(self.server.calls, [])
        self.assertIn('Saved webhook route unavailable', self.reject(self.launch(task=run / 'task.md', resume=True)))
        self.assertFalse((run / 'handoff/state.json').exists())
        (run / 'handoff').mkdir(exist_ok=True)
        (run / 'handoff/state.json').write_text(json.dumps(dict(job=True)))
        err = self.sync_command('codex', '/repair-route', run, '--from', 'old-name', '--to', 'other', success=False)
        self.assertIn('pending desktop sync', err)
        self.assertEqual(origin.read_text(), original)

    def test_mac_alert_contains_no_user_input(self):
        from unittest.mock import patch
        sys.path.insert(0, str(BIN))
        try:
            import relaybot_routes
        finally:
            sys.path.pop(0)
        with patch.dict(os.environ, self.env, clear=True), patch.object(sys, 'platform', 'darwin'), \
                patch.object(subprocess, 'run') as notify:
            relaybot_routes.alert()
            notify.assert_not_called()
            os.environ['RELAYBOT_LOCAL_ALERTS'] = '1'
            notify.side_effect = OSError
            relaybot_routes.alert()
            args = notify.call_args[0][0]
            self.assertEqual(args[:2], ['/usr/bin/osascript', '-e'])
            self.assertIn('--pending', args[2])
            self.assertNotIn(str(self.root), args[2])
            self.assertNotIn('synthetic-test-value', args[2])

    def test_resume_binding(self):
        self.endpoint(200, bot='other')
        for backend in ('exec', 'claude'):
            run = self.finish(self.launch(backend), 'done')
            follow = run / 'followup.md'
            follow.write_text('continue')
            other = self.root / 'other work'
            other.mkdir(exist_ok=True)
            for kwargs, problem in [(dict(bot='other'), 'route mismatch'), (dict(work=other), 'different workdir')]:
                with self.subTest(backend=backend, kwargs=kwargs):
                    self.trace.write_text('')
                    before = {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}
                    err = self.reject(self.launch(backend, task=follow, resume=True, **kwargs))
                    self.assertIn(problem, err)
                    self.assertEqual(self.server.calls, [])
                    self.assertEqual(len(list(run.glob('turn-*'))), 1)
                    self.assertEqual(before, {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()})
                    self.assertEqual(self.records(), [])  # the agent never ran
            alias = self.root / f'alias-{backend}'
            alias.symlink_to(self.work)
            self.finish(self.launch(backend, task=follow, resume=True, work=alias), 'done')

    def test_delivery_and_resend(self):
        self.endpoint(503)
        run = self.finish(self.launch(), 'done', delivered=False)
        turn = run / (run / 'pause').read_text().strip()
        delivery = json.loads((turn / 'delivery.json').read_text())
        self.assertEqual((delivery['delivered'], delivery['attempts'], delivery['last_error']), (False, 1, 'HTTP 503'))
        self.assertEqual(json.loads((run / 'status.json').read_text())['delivery'], delivery)
        self.assertNotIn('synthetic-test-value', (turn / 'event.json').read_text())

        def resend(*args, rc=0):
            proc = subprocess.run([BIN / 'codex-run', '/resend', run, *args], env=self.env,
                                  capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
            self.assertNotIn('synthetic-test-value', proc.stdout + proc.stderr)
            return proc.stdout

        self.trace.write_text('')
        self.assertIn('last_error=HTTP 503', resend(rc=1))
        self.endpoint(200)
        self.assertIn('delivered=true attempts=3', resend())
        self.assertEqual(self.records(), [])  # the task is never rerun
        body = self.server.calls[-1][2]
        self.assertEqual((body['event'], body['reply'], body['turn_id'], body['resent'], body['delivery_attempt']),
                         ('done', DONE, turn.name, True, 3))
        status = json.loads((run / 'status.json').read_text())
        self.assertEqual((status['status'], status['delivery']['delivered'], status['delivery']['attempts']), ('done', True, 3))
        calls = len(self.server.calls)
        self.assertIn('already delivered', resend())
        self.assertEqual(len(self.server.calls), calls)
        resend('--force')
        self.assertEqual(len(self.server.calls), calls + 1)
        # Older turns stay addressable; status.json keeps describing the current turn.
        follow = run / 'followup.md'
        follow.write_text('again')
        self.server.calls.clear()
        self.finish(self.launch(task=follow, resume=True), 'done')
        resend(turn.name, '--force')
        self.assertEqual(self.server.calls[-1][2]['turn_id'], turn.name)
        self.assertNotEqual(json.loads((run / 'status.json').read_text())['turn_id'], turn.name)
        for bad in ('turn-missing', '../x'):
            proc = subprocess.run([BIN / 'codex-run', '/resend', run, bad], env=self.env, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)

    def test_concurrent_resume(self):
        run = self.finish(self.launch(), 'done')
        follow = run / 'followup.md'
        follow.write_text('continue')
        gate = self.root / 'gate'
        proc = self.launch('app', task=follow, resume=True, hold=str(gate), reply=AUTH)
        try:
            for _ in range(250):
                if gate.exists() or proc.poll() is not None:
                    break
                time.sleep(0.02)
            self.assertTrue(gate.exists())
            self.assertFalse((run / 'last.md').exists())
            pause = (run / 'pause').read_bytes()
            self.trace.write_text('')
            self.reject(self.launch(task=follow, resume=True))
            self.assertEqual((run / 'pause').read_bytes(), pause)
            self.assertEqual(self.records(), [])
        finally:
            if gate.exists():
                gate.unlink()
            self.finish(proc, 'done')

    def test_resume_session_id_argument(self):
        for backend, sid in [('exec', 'session-a'), ('app', 'session-a'), ('claude', None)]:
            with self.subTest(backend=backend):
                a = self.finish(self.launch(backend), 'done')
                follow = a / 'followup.md'
                follow.write_text('second turn')
                saved = (a / 'session').read_text().strip()
                if sid:
                    self.assertEqual(saved, sid)
                turns = len(list(a.glob('turn-*')))
                pause = (a / 'pause').read_bytes()
                # A different ID is refused before anything starts.
                self.trace.write_text('')
                err = self.reject(self.launch(backend, task=follow, resume=True, sid_arg='some-other-session'))
                self.assertIn('session ID mismatch', err)
                self.assertEqual((len(list(a.glob('turn-*'))), (a / 'pause').read_bytes()), (turns, pause))
                self.assertEqual((self.records(), self.server.calls), ([], []))
                # The saved ID is accepted and the backend still sees a plain resume.
                self.finish(self.launch(backend, task=follow, resume=True, sid_arg=saved), 'done')
                self.assertEqual(len(list(a.glob('turn-*'))), turns + 1)
        self.reject(self.launch(task=self.task, sid_arg='x'))  # a session ID needs resume
        self.assertEqual(self.server.calls, [])

    def wait_for(self, check, what, seconds=10):
        for _ in range(int(seconds / 0.02)):
            if check():
                return
            time.sleep(0.02)
        self.fail('timed out waiting for ' + what)

    def detach(self, gate, **kw):
        """Start a detached turn held open by the backend; returns (run_dir, worker_pid)."""
        started = time.monotonic()
        proc = self.launch('app', detach=True, hold=str(gate), **kw)
        out, err = proc.communicate(timeout=5)  # a worker holding the stdout pipe would block here
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertLess(time.monotonic() - started, 5)
        m = re.fullmatch(r'started run_dir=(.+)\n', out)
        self.assertIsNotNone(m, out + err)
        self.assertEqual(err, '')
        run = Path(m.group(1))
        self.wait_for(gate.exists, 'the backend to start')
        pid = int((run / 'pid').read_text())
        os.kill(pid, 0)  # the worker, not the exited launcher, is recorded
        self.assertNotEqual(pid, proc.pid)
        self.assertFalse((run / 'status.json').exists())
        self.assertEqual(self.server.calls, [])
        return run, pid

    def gone(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def test_detach_runs_in_background(self):
        gate = self.root / 'gate'
        run, pid = self.detach(gate)
        follow = run / 'followup.md'
        follow.write_text('next')
        # The worker keeps the run lock after the launcher exited.
        self.trace.write_text('')
        for detached in (False, True):
            err = self.reject(self.launch(task=follow, resume=True, detach=detached))
            self.assertIn('already in progress', err)
        self.assertEqual(self.records(), [])
        gate.unlink()
        self.wait_for(lambda: self.server.calls, 'the webhook event')
        self.wait_for(lambda: self.gone(pid), 'the worker to exit')
        self.assertEqual([c[2]['event'] for c in self.server.calls], ['done'])
        self.assertEqual((run / 'exit').read_text().strip(), '0')
        self.assertEqual(json.loads((run / 'status.json').read_text())['status'], 'done')
        self.assertEqual((run / 'last.md').read_text(), DONE)
        log = (run / 'log.txt').read_text()
        self.assertNotIn('started run_dir', log)
        self.assertIn('status=done', log.splitlines()[-1])
        # The lock is free again: a detached resume with the saved session ID runs the same way.
        self.server.calls.clear()
        gate = self.root / 'gate2'
        sid = (run / 'session').read_text().strip()
        out = self.launch('app', task=follow, resume=True, detach=True, sid_arg=sid, hold=str(gate), reply=AUTH)
        stdout, stderr = out.communicate(timeout=5)
        self.assertEqual((out.returncode, stdout), (0, f'started run_dir={run}\n'), stderr)
        self.wait_for(gate.exists, 'the resumed backend')
        pid = int((run / 'pid').read_text())
        os.kill(pid, 0)
        gate.unlink()
        self.wait_for(lambda: self.gone(pid), 'the resumed worker to exit')
        self.assertEqual([c[2]['event'] for c in self.server.calls], ['done'])
        self.assertEqual((run / 'last.md').read_text(), AUTH)
        self.assertEqual(len(list(run.glob('turn-*'))), 2)

    def test_detach_signals(self):
        # SIGHUP (the caller's shell going away) is ignored; a stop sent to the PID file reaches the backend.
        for stop in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=stop.name):
                gate = self.root / 'gate'
                run, pid = self.detach(gate)
                os.kill(pid, signal.SIGHUP)
                time.sleep(0.5)
                os.kill(pid, 0)
                self.assertTrue(gate.exists())
                self.assertFalse((run / 'exit').exists())
                os.kill(pid, stop)
                self.wait_for(lambda: self.server.calls, 'the webhook event')
                self.wait_for(lambda: self.gone(pid), 'the worker to exit')
                gate.unlink(missing_ok=True)
                self.assertEqual((run / 'exit').read_text().strip(), '143')
                payload = self.server.calls[-1][2]
                self.assertIn(stop.name, payload['message'])
                self.assertEqual((payload['event'], payload['outcome']), ('failed', 'interrupted'))
                self.server.calls.clear()
        gate = self.root / 'gate'
        run, pid = self.detach(gate)
        os.kill(pid, signal.SIGHUP)
        gate.unlink()
        self.wait_for(lambda: self.server.calls, 'the webhook event')
        self.assertEqual(self.server.calls[-1][2]['event'], 'done')

    def test_detach_fails_in_foreground(self):
        run = self.finish(self.launch('app'), 'done')
        follow = run / 'followup.md'
        follow.write_text('next')
        (self.root / 'file').write_text('not a directory')
        cases = [
            dict(task=self.root / 'missing task'),                          # unreadable task file
            dict(task=follow, resume=True, sid_arg='some-other-session'),   # resume mismatch
            dict(task=self.task, sid_arg='session-a'),                      # a session ID needs resume
            dict(task=self.task, work=self.root / 'file' / 'x'),            # unusable workdir
        ]
        pause = (run / 'pause').read_bytes()
        self.trace.write_text('')
        for kw in cases:
            with self.subTest(kw=kw):
                proc = self.launch('app', detach=True, **kw)
                out, err = proc.communicate(timeout=5)
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn('started run_dir', out)
                self.assertTrue(err.strip())
        # A bare --detach and a lock conflict also fail at once.
        proc = subprocess.run([str(BIN / 'codex-run'), '--detach', 'test'], env=self.env, capture_output=True, text=True, timeout=5)
        self.assertEqual((proc.returncode, proc.stdout), (2, ''))
        self.assertIn('usage:', proc.stderr)
        fd = os.open(run, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            proc = self.launch('app', task=follow, resume=True, detach=True)
            out, err = proc.communicate(timeout=5)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn('started run_dir', out)
            self.assertIn('already in progress', err)
        finally:
            os.close(fd)
        self.assertEqual((run / 'pause').read_bytes(), pause)
        self.assertEqual((len(list(run.glob('turn-*'))), self.records(), self.server.calls), (1, [], []))

    def test_projects(self):
        subprocess.run(['git', 'init', '-q', str(self.work)], check=True)
        alias = self.root / 'alias'
        alias.symlink_to(self.work)
        fallback = self.root / 'codex-for-grok'
        subprocess.run(['git', 'init', '-q', str(fallback)], check=True)
        sub = self.work / 'sub'
        sub.mkdir()
        existing = {'id': 'matched', 'name': 'work', 'roots': [{'path': str(self.work)}]}
        default = {'id': 'default', 'roots': [{'path': str(fallback)}]}
        for wd, projects, error, creates, expected in [
            (alias, [default], False, True, 'created'), (self.work, [default], True, True, 'default'),
            (self.work, [default, existing], False, False, 'matched'), (sub, [default], False, False, 'default'),
            (self.root, [default], False, False, 'default'), (fallback, [], False, False, None),
        ]:
            self.trace.write_text('')
            self.finish(self.launch('app', work=wd, projects=projects, create_error=error), 'done')
            requests = {r['method']: r['params'] for r in self.records() if 'method' in r}
            self.assertEqual('project/create' in requests, creates)
            if creates:
                self.assertEqual(requests['project/create'], dict(name='work', roots=[dict(path=str(self.work))],
                                                                 idempotencyKey='relaybot:' + str(self.work)))
            self.assertEqual(requests['thread/start'].get('projectId'), expected)

        del self.env['RELAYBOT_DEFAULT_WORKDIR']
        grok_project = {'id': 'grok', 'roots': [{'path': str(self.root / 'Documents/codex-for-grok')}]}
        self.trace.write_text('')
        self.finish(self.launch('app', work=sub, projects=[grok_project]), 'done')
        self.assertEqual([r['params'].get('projectId') for r in self.records() if r.get('method') == 'thread/start'],
                         ['grok'])

    def test_worktree_projects(self):
        main = self.root / 'repo'
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-C', str(main)]
        subprocess.run(['git', 'init', '-q', str(main)], check=True)
        subprocess.run(git + ['commit', '-q', '--allow-empty', '-m', 'init'], check=True)
        linked = self.root / '_wt-feature'
        codex_wt = self.root / '.codex/worktrees/a1b2/repo'
        subprocess.run(git + ['worktree', 'add', '-q', str(linked)], check=True)
        subprocess.run(git + ['worktree', 'add', '-q', '--detach', str(codex_wt)], check=True)
        main_project = {'id': 'main', 'name': 'repo', 'roots': [{'path': str(main)}]}
        multi = {'id': 'multi', 'name': 'repo', 'roots': [{'path': str(main)}, {'path': str(self.work)}]}
        exact = {'id': 'exact', 'name': '_wt-feature', 'roots': [{'path': str(linked)}]}
        default = {'id': 'default', 'roots': [{'path': str(self.root / 'codex-for-grok')}]}
        for wd, projects, expected in [
            (linked, [default, multi, main_project], 'main'),       # linked worktree -> main repo's project
            (codex_wt, [default, main_project], 'main'),             # Codex-managed worktree, same rule
            (linked, [default, main_project, exact], 'exact'),       # exact root still wins
            (linked, [default], 'created'),                          # none: create for the main root
        ]:
            self.trace.write_text('')
            run = self.finish(self.launch('app', work=wd, projects=projects), 'done')
            requests = {r['method']: r['params'] for r in self.records() if 'method' in r}
            self.assertEqual(requests['thread/start'].get('projectId'), expected)
            self.assertEqual(real(requests['thread/start']['cwd']), str(wd))
            self.assertIn('codex://threads/' + (run / 'session').read_text().strip(), (run / 'log.txt').read_text())
            if expected == 'created':
                self.assertEqual(requests['project/create'], dict(name='repo', roots=[dict(path=str(main))],
                                                                 idempotencyKey='relaybot:' + str(main)))
            else:
                self.assertNotIn('project/create', requests)

    def test_managed_worktree(self):
        repo = self.root / 'example repo'
        git = ['git', '-C', str(repo)]
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(repo)], check=True)
        subprocess.run(git + ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                              'commit', '-q', '--allow-empty', '-m', 'init'], check=True)
        subprocess.run(git + ['branch', 'existing'], check=True)
        subprocess.run(git + ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                              'commit', '-q', '--allow-empty', '-m', 'second'], check=True)
        self.env['RELAYBOT_DEFAULT_WORKDIR'] = str(repo)
        for branch, base in [('existing', 'HEAD~1'), ('feature/new', 'HEAD')]:
            self.trace.write_text('')
            run = self.finish(self.launch('app', work=repo, branch=branch), 'done')
            wt = Path((run / 'worktree').read_text().rstrip('\n'))
            self.assertEqual(wt.parents[1], Path(self.env['CODEX_HOME']) / 'worktrees')
            self.assertRegex(wt.parent.name, r'^[a-f0-9]{4}$')
            self.assertEqual(wt.name, repo.name)
            self.assertEqual(self.payload['workdir'], str(wt))
            at = ['git', '-C', str(wt)]
            self.assertEqual(subprocess.check_output(at + ['symbolic-ref', '--short', 'HEAD'], text=True).strip(), branch)
            self.assertEqual(subprocess.check_output(at + ['rev-parse', 'HEAD']), subprocess.check_output(git + ['rev-parse', base]))
            req = {r['method']: r['params'] for r in self.records() if 'method' in r}
            self.assertEqual(req['thread/start']['cwd'], str(wt))
            self.assertEqual(req['thread/start']['projectId'], 'created')
            self.assertEqual(req['project/create']['roots'], [{'path': str(repo)}])
            owner = Path(subprocess.check_output(at + ['rev-parse', '--path-format=absolute', '--git-path',
                                                       'codex-thread.json'], text=True).strip())
            sid = (run / 'session').read_text().strip()
            self.assertEqual(json.loads(owner.read_text()), dict(version=1, ownerThreadId=sid))
            follow = run / 'followup.md'
            follow.write_text('continue exactly here')
            for wd in (repo, wt):
                self.trace.write_text('')
                self.finish(self.launch('app', work=wd, task=follow, resume=True, resume_cwd=str(wt)), 'done')
                self.assertEqual(self.payload['workdir'], str(wt))
                self.assertEqual([r.get('turn') for r in self.records() if 'turn' in r], [sid])
                self.assertFalse(any(r.get('method') == 'thread/start' for r in self.records()))

        # A mismatched caller workdir is rejected before the backend or any webhook.
        self.trace.write_text('')
        self.assertIn('different workdir', self.reject(self.launch('app', work=self.work, task=follow, resume=True)))
        self.assertEqual((self.records(), self.server.calls), ([], []))
        for wd, cfg in [(repo, {'effective_cwd': str(repo)}), (repo, {'fallback': True})]:
            self.trace.write_text('')
            self.finish(self.launch('app', work=wd, task=follow, resume=True, resume_cwd=str(wt), **cfg), 'failed', 1)
            self.assertFalse(any('turn' in r or 'exec' in r.get('argv', []) for r in self.records()))
        owner.write_text(json.dumps(dict(version=1, ownerThreadId='different')))
        self.trace.write_text('')
        self.finish(self.launch('app', work=repo, task=follow, resume=True, resume_cwd=str(wt)), 'failed', 1)
        self.assertFalse(any(r.get('method') == 'thread/resume' for r in self.records()))
        subprocess.run(git + ['worktree', 'remove', str(wt)], check=True)
        self.finish(self.launch('app', work=wt, task=follow, resume=True, resume_cwd=str(wt)), 'failed', 1)
        self.assertFalse(wt.exists())

        root = wt.parents[1]
        slots = set(root.iterdir())
        for wd, branch, cfg in [(repo, 'main', {}), (repo, 'existing', {}), (repo, '-b', {}),
                                (repo, 'blocked', {'create_error': True}), (self.work, 'new', {}),
                                (self.root / 'missing', 'new', {})]:
            self.trace.write_text('')
            self.finish(self.launch('app', work=wd, branch=branch, **cfg), 'failed', 1)
            self.assertFalse(any(r.get('method') == 'thread/start' or 'turn' in r for r in self.records()))
            self.assertEqual(set(root.iterdir()), slots)
        self.assertFalse((self.root / 'missing').exists())
        self.reject(self.launch('claude', work=repo, branch='feature/claude'))
        self.finish(self.launch('exec', work=repo, branch='feature/forced'), 'failed', 1)

        rejected = self.finish(self.launch('app', work=repo, branch='retry', start_error=True), 'failed', 1)
        self.assertFalse((rejected / 'worktree').exists())
        self.assertEqual(set(root.iterdir()), slots)
        # The rejected launch left a local branch. Competing retries can only check it out once.
        retries = [self.launch('app', work=repo, branch='retry') for _ in range(4)]
        for proc in retries:
            proc.communicate(timeout=20)
        self.assertEqual(sorted(p.returncode for p in retries), [0, 1, 1, 1])
        self.assertEqual(len(set(root.iterdir()) - slots), 1)

    def test_transport(self):
        for code in (200, 301, 302, 303, 307, 308):
            self.endpoint(code)
            run = self.finish(self.launch(), 'done', delivered=False)
            # No fallback execution when transport failed.
            self.assertEqual(len([r for r in self.records() if 'turn' in r]), 1)
            self.trace.write_text('')
            self.assertEqual(self.transport_calls, [('POST', code)])
            queue = self.home / 'outbox.jsonl'
            if code == 200:
                self.assertFalse(queue.exists())
            else:
                records = [json.loads(x) for x in queue.read_text().splitlines()]
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]['event'], 'done')
                self.assertNotIn('synthetic-test-value', queue.read_text() + (run / 'log.txt').read_text())
                queue.unlink()

    def test_agent_registry_marks_used(self):
        used = self.home / 'used-agents.json'
        self.assertFalse(used.exists())
        self.finish(self.launch('exec'), 'done')
        data = json.loads(used.read_text())
        self.assertIn('codex', data['agents'])
        self.finish(self.launch('claude'), 'done')
        data = json.loads(used.read_text())
        self.assertEqual(set(data['agents']), {'codex', 'claude'})
        listed = subprocess.check_output(
            [sys.executable, str(BIN / 'agent_registry.py'), '--list'], env=self.env, text=True)
        self.assertEqual(listed.splitlines(), ['codex', 'claude'])

    def test_all_run_requires_registry(self):
        task = self.root / 'all-task.md'
        task.write_text('compare retry handling')
        proc = subprocess.run([str(BIN / 'all-run'), 'test', str(self.work), str(task)],
                              env=self.env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('no agents', proc.stderr.lower())
        self.assertFalse(self.server.calls)

    def test_all_run_parallel_readonly_incremental(self):
        self.finish(self.launch('exec', reply='codex says shared'), 'done')
        self.finish(self.launch('claude', reply='claude says shared'), 'done')
        self.server.calls.clear()
        self.trace.write_text('')
        task = self.root / 'all-task.md'
        task.write_text('compare retry handling')
        self.webhook(agent_id=self.AGENT)
        env = dict(self.env, FIXTURE=json.dumps({'reply': 'agent analysis ok'}), RELAYBOT_FORCE_EXEC='1')
        proc = subprocess.run([str(BIN / 'all-run'), 'id:' + self.AGENT, str(self.work), str(task)],
                              env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        m = re.search(r'run_dir=(\S+) exit=0 session=\s*status=done', proc.stdout)
        self.assertIsNotNone(m, proc.stdout)
        run = Path(m.group(1))
        self.assertTrue(run.name.startswith('all-run-'))
        self.assertEqual(json.loads((run / 'origin.json').read_bytes())['agent_id'], self.AGENT)
        # Two agent progress events + one final comparison.
        self.assertEqual(len(self.server.calls), 3, [c[2].get('all_phase') for c in self.server.calls])
        payloads = [c[2] for c in self.server.calls]
        self.assertTrue(all(p.get('source') == 'all-run' for p in payloads))
        agent_events = [p for p in payloads if p.get('all_phase') == 'agent']
        final_events = [p for p in payloads if p.get('all_phase') == 'final']
        self.assertEqual(len(agent_events), 2)
        self.assertEqual(len(final_events), 1)
        self.assertEqual({p['agent']['id'] for p in agent_events}, {'codex', 'claude'})
        for p in agent_events:
            self.assertTrue(p['agent'].get('run_dir'))
            self.assertTrue(p.get('session_id') or p['agent'].get('session_id'))
            self.assertIn(str(run), p['reply'])
            self.assertIn('still_running', p['reply'])
        final = final_events[0]
        self.assertEqual(final['event'], 'done')
        self.assertEqual(final.get('still_running'), [])
        self.assertIn('Agree / differ', final['reply'])
        self.assertEqual({a['id'] for a in final['agents']}, {'codex', 'claude'})
        # Read-only flags reached the stubs.
        records = self.records()
        claude = [r for r in records if r.get('permission_mode') == 'plan']
        self.assertTrue(claude)
        self.assertFalse(claude[-1]['skip_permissions'])
        self.assertIn('useAutoModeDuringPlan', claude[-1].get('settings') or '')
        exec_calls = [r['argv'] for r in records if 'exec' in r.get('argv', [])]
        self.assertTrue(any('sandbox_mode=read-only' in ' '.join(args) for args in exec_calls))
        for agent in final['agents']:
            self.assertEqual(Path(agent['run_dir'], 'prompt.md').read_text(), 'compare retry handling')
            self.assertEqual(json.loads(Path(agent['run_dir'], 'origin.json').read_bytes())['agent_id'], self.AGENT)
        self.sync_command('all', '/resend', run, 'turn-agent-codex', '--force')
        self.assertEqual(self.server.calls[-1][2]['all_phase'], 'agent')

    def test_all_run_early_finisher_while_others_running(self):
        self.finish(self.launch('exec'), 'done')
        self.finish(self.launch('claude'), 'done')
        self.server.calls.clear()
        # Hold Claude until a release file appears; Codex finishes immediately so its
        # progress webhook arrives while Claude is still listed as running.
        release = self.root / 'claude-release'
        release.unlink(missing_ok=True)
        slow = self.root / 'slow-claude'
        slow.write_text('''#!/usr/bin/env bash
if [ -n "${RELAYBOT_CLAUDE_PERMISSION_MODE:-}" ]; then
  while [ ! -f "$RELEASE" ]; do sleep 0.05; done
fi
exec "$(dirname "$0")/real-fake-claude" "$@"
''')
        slow.chmod(0o755)
        real = Path(self.env['RELAYBOT_CLAUDE_BIN'])
        (self.root / 'real-fake-claude').write_bytes(real.read_bytes())
        (self.root / 'real-fake-claude').chmod(0o755)
        task = self.root / 'all-stagger.md'
        task.write_text('staggered finish')
        env = dict(self.env, RELAYBOT_CLAUDE_BIN=str(slow), RELAYBOT_FORCE_EXEC='1',
                   RELEASE=str(release), FIXTURE=json.dumps({'reply': 'codex quick'}))
        proc = subprocess.Popen([str(BIN / 'all-run'), 'test', str(self.work), str(task)],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        # Wait until Codex's progress event is posted (Claude still held).
        deadline = time.time() + 15
        first = None
        while time.time() < deadline:
            agent_progress = [c[2] for c in self.server.calls
                              if c[2].get('all_phase') == 'agent']
            if agent_progress:
                first = agent_progress[0]
                break
            time.sleep(0.05)
        self.assertIsNotNone(first, 'no early agent webhook')
        self.assertEqual(first['agent']['id'], 'codex')
        self.assertEqual(first['agent']['status'], 'done')
        self.assertIn('claude', first.get('still_running') or [])
        self.assertFalse(any(c[2].get('all_phase') == 'final' for c in self.server.calls))
        # Release Claude and wait for completion.
        release.touch()
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, out + err)
        payloads = [c[2] for c in self.server.calls]
        phases = [p.get('all_phase') for p in payloads]
        self.assertEqual(phases.count('agent'), 2)
        self.assertEqual(phases.count('final'), 1)
        self.assertEqual(phases[-1], 'final')
        self.assertIn('Agree / differ', payloads[-1]['reply'])

    def test_all_run_one_failure_does_not_block_others(self):
        self.finish(self.launch('exec'), 'done')
        self.finish(self.launch('claude'), 'done')
        self.server.calls.clear()
        # Codex fails; Claude succeeds. Both agent events + final comparison.
        fail = self.root / 'fail-codex'
        fail.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
cfg = json.loads(os.environ["FIXTURE"])
if "exec" in sys.argv:
    text = sys.stdin.read()
    print("session id:", cfg.get("sid", "session-fail"))
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text("codex blew up")
    sys.exit(1)
sys.exit(97)
''')
        fail.chmod(0o755)
        task = self.root / 'all-fail.md'
        task.write_text('one failure')
        env = dict(self.env, RELAYBOT_CODEX_BIN=str(fail), RELAYBOT_FORCE_EXEC='1',
                   FIXTURE=json.dumps({'reply': 'claude ok',
                                       'sid': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}))
        proc = subprocess.run([str(BIN / 'all-run'), 'test', str(self.work), str(task)],
                              env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payloads = [c[2] for c in self.server.calls]
        agent_events = [p for p in payloads if p.get('all_phase') == 'agent']
        by_id = {p['agent']['id']: p for p in agent_events}
        self.assertEqual(by_id['codex']['event'], 'failed')
        self.assertEqual(by_id['claude']['event'], 'done')
        # Failure of one still lists the other as running (or already done) without blocking.
        self.assertTrue(any(p.get('all_phase') == 'final' for p in payloads))
        final = [p for p in payloads if p.get('all_phase') == 'final'][0]
        self.assertEqual(final['event'], 'done')
        self.assertIn('Agree / differ', final['reply'])


if __name__ == '__main__':
    os.umask(0o022)
    unittest.main(verbosity=2)
