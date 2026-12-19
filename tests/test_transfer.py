import base64
import contextlib
import io
import json
import hashlib
import concurrent.futures
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import collector
import launch
import server
import transfer
from transfer import Transfers, WorkerError
import transfer_worker

PROFILE = {'id':'codex:.codex-isolated','agent':'codex','home':'.codex-isolated','label':'격리 환경','environment':'isolated','available':True}
HOSTS = [{'name':'remote','label':'원격 기기','local':True},
         {'name':'local','label':'로컬 기기','local':False,'ssh':'local','python':'/usr/bin/python3'}]


def raised_id(request):
    return hashlib.sha256(request.encode()).hexdigest()[:32]


class CoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.flow = Transfers(HOSTS, self.temp.name)
        self.source = {'host':'local','agent':'codex','home':'.codex-isolated','id':'a'*32,'cwd':'/work','phase':'working'}
        self.target = {'host':'remote','agent':'codex','account':PROFILE['id']}
        self.calls = []
        self.phase = 'idle'
        self.fingerprint = 'snapshot1'
        def rpc(host, op, args=None, timeout=30):
            self.calls.append((host['name'],op))
            self.flow.runtime_paths[host['name']] = '/safe/runtime.pyz'
            if op=='profiles': return {'profiles':[PROFILE]}
            if op=='interrupt': return {'confirmed':True,'safeToTransfer':True,'phase':'idle','revision':'state1'}
            if op=='state': return {'safeToTransfer':self.phase=='idle','revision':'state1'}
            if op=='inspect': return {'fingerprint':self.fingerprint}
            if op=='export': return {'sha256':'b'*64,'summary':{'fingerprint':'snapshot1','head':'c'*40,'sourceEnvironment':'isolated'}}
            if op=='cleanup': return {'ok':True}
            if op=='prepare':
                self.assertEqual(args['metadata']['sourceEnvironment'],'isolated')
                return {'cwd':'/new/work','warnings':[]}
            raise AssertionError(op)
        self.flow.rpc = rpc
        self.flow._copy = lambda *args: self.calls.append(('transport','copy'))
    def tearDown(self): self.temp.cleanup()
    def test_remote_terminal_command_has_absolute_binary_and_quoted_args(self):
        command=self.flow.command(HOSTS[1],['-I','/path with space/runtime.pyz','exec','f'*32],tty=True)
        self.assertTrue(Path(command[0]).is_absolute())
        self.assertIn('-tt',command)
        self.assertIn("'/path with space/runtime.pyz'",command[-1])
    def test_a_current_profile_list_stands_though_a_forced_read_failed_since(self):
        self.flow.rpc=lambda *a,**k:{'profiles':[{'id':'p1'}]}
        self.assertEqual(self.flow.profiles(HOSTS[1]),[{'id':'p1'}])
        def fail(*a,**k):raise RuntimeError('offline')
        self.flow.rpc=fail
        with self.assertRaises(RuntimeError):self.flow.profiles(HOSTS[1],refresh=True)
        self.assertEqual(self.flow.profiles(HOSTS[1]),[{'id':'p1'}],'the current list is not hidden by the failure')
    def test_profile_failure_does_not_retry_automatically(self):
        def fail(*a,**k):self.calls.append(('host','probe'));raise RuntimeError('offline')
        self.flow.rpc=fail
        for _ in range(2):
            with self.assertRaises(RuntimeError):self.flow.profiles(HOSTS[1])
        self.assertEqual(len(self.calls),1)
        with self.assertRaises(RuntimeError):self.flow.profiles(HOSTS[1],refresh=True)
        self.assertEqual(len(self.calls),2)
    def test_profile_failure_expires_after_bounded_time(self):
        def fail(*a,**k):self.calls.append(('host','probe'));raise RuntimeError('offline')
        self.flow.rpc=fail
        with patch('transfer.time.monotonic',return_value=1000.0):
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError,'offline'):self.flow.profiles(HOSTS[1])
        self.assertEqual(len(self.calls),1)
        with patch('transfer.time.monotonic',return_value=1000.0+transfer.PROFILE_FAILURE_TTL+1):
            with self.assertRaises(RuntimeError):self.flow.profiles(HOSTS[1])
        self.assertEqual(len(self.calls),2)
    def test_an_expired_profile_list_is_answered_at_once_and_read_again_once_in_the_background(self):
        release,reads=threading.Event(),[]
        def rpc(host,op,args=None,timeout=30):
            reads.append(threading.current_thread())
            if len(reads)>1 and not release.wait(30):raise RuntimeError('fixture never released')
            return {'profiles':[{'id':'p%d'%len(reads)}],'launcher':{'available':True,'label':'L%d'%len(reads)}}
        self.flow.rpc=rpc
        self.addCleanup(release.set)
        clock=[1000.0]
        with patch('transfer.time.monotonic',side_effect=lambda:clock[0]),\
             concurrent.futures.ThreadPoolExecutor(1) as pool:
            self.assertEqual(self.flow.profiles(HOSTS[1]),[{'id':'p1'}])
            clock[0]+=121
            # Expired: the request is answered from the list it has, never waiting for the host.
            self.assertEqual(pool.submit(self.flow.profiles,HOSTS[1]).result(timeout=10),[{'id':'p1'}])
            self.assertEqual(self.flow.launcher(HOSTS[1])['label'],'L1')
            self.assertEqual(len(reads),2)
            self.assertIsNot(reads[1],threading.current_thread())
            # While that read runs, no second one starts.
            self.assertEqual(self.flow.profiles(HOSTS[1]),[{'id':'p1'}])
            self.assertEqual(len(reads),2)
            release.set()
            deadline=time.time()+30
            while 'local' in self.flow.profile_reading and time.time()<deadline:time.sleep(0.01)
            self.assertEqual(self.flow.profiles(HOSTS[1]),[{'id':'p2'}])
            self.assertEqual(self.flow.launcher(HOSTS[1])['label'],'L2')
            # A forced read (a plan's) still asks the host in the caller's own request.
            self.assertEqual(self.flow.profiles(HOSTS[1],refresh=True),[{'id':'p3'}])
            self.assertIs(reads[2],threading.current_thread())
            # A failure since the list expired is reported as before, and not retried.
            def fail(*a,**k):reads.append('failed');raise RuntimeError('offline')
            self.flow.rpc=fail
            clock[0]+=100
            with self.assertRaises(RuntimeError):self.flow.profiles(HOSTS[1],refresh=True)
            clock[0]+=21
            with self.assertRaisesRegex(RuntimeError,'offline'):self.flow.profiles(HOSTS[1])
            self.assertEqual(reads[3:],['failed'])
    def record(self, identifier, **fields):
        """A transfer record an earlier board release left (transfers are no longer started)."""
        folder=Path(self.temp.name)/'transfers'/identifier;folder.mkdir(parents=True,mode=0o700)
        record={'id':identifier,'status':'failed','source':{'host':'local','agent':'codex','home':'.codex-isolated','id':'a'*32,'cwd':'/work'},
                'target':self.target,'startedAt':1,'sourceStopped':True,'targetPreparation':'not_started',
                'archiveCleanupHosts':['local','remote'],'archiveCleanupPending':True,**fields}
        transfer_worker.save(folder/'transfer.json',record)
        return folder/'transfer.json'
    def test_failed_cleanup_is_pending_and_explicit_retry_keeps_failure_state(self):
        identifier=raised_id('left-failed')
        path=self.record(identifier,archiveCleanupHosts=['remote'])
        result=self.flow.cleanup_pending(identifier)
        self.assertFalse(result['archiveCleanupPending'])
        self.assertEqual([host for host,op in self.calls if op=='cleanup'],['remote'])
        self.assertEqual(json.loads(path.read_text())['status'],'failed')
    def test_unknown_prepare_defers_target_until_status_confirms_no_active_prepare(self):
        original=self.flow.rpc
        status=[None]
        def lost(host,op,args=None,timeout=30):
            if op=='status':
                if isinstance(status[0],Exception):raise status[0]
                return status[0]
            return original(host,op,args,timeout)
        self.flow.rpc=lost
        identifier=raised_id('left-unknown')
        path=self.record(identifier,targetPreparation='unknown',archiveCleanupHosts=['remote'])
        # A busy helper lock or an inconsistent receipt keeps the archive.
        for reply in (WorkerError('이전 파일을 사용 중입니다.'),RuntimeError('fixture ssh down'),{'prepared':False,'started':True},{'prepared':'no'}):
            status[0]=reply
            result=self.flow.cleanup_pending(identifier)
            self.assertEqual(result['deferredHosts'],['remote'],reply)
            self.assertTrue(result['archiveCleanupPending'])
        # Status succeeded with no launch or start receipt: no prepare holds the archive.
        status[0]={'prepared':False,'started':False}
        self.assertFalse(self.flow.cleanup_pending(identifier)['archiveCleanupPending'])
        self.assertEqual([host for host,op in self.calls if op=='cleanup'],['remote'])
        self.assertEqual(json.loads(path.read_text())['targetPreparation'],'unknown')
    def test_a_held_record_cannot_be_cleaned_at_the_same_time(self):
        identifier=raised_id('left-held')
        folder=self.record(identifier,status='copying').parent
        archive=folder/'workspace.tar.gz';archive.write_bytes(b'fixture active archive');archive.chmod(0o600)
        with self.flow.coordinator_operation(identifier):
            with self.assertRaisesRegex(RuntimeError,'진행 중'):self.flow.cleanup_pending(identifier)
        self.assertTrue(archive.exists())
        self.assertFalse(any(op=='cleanup' for _,op in self.calls))
    def test_stale_coordinator_archive_is_exact_private_regular_cleanup_only(self):
        identifier=raised_id('left-copying')
        folder=self.record(identifier,status='copying',archiveCleanupHosts=[],archiveCleanupPending=False).parent
        archive=folder/'workspace.tar.gz';archive.write_bytes(b'fixture crash archive');archive.chmod(0o600)
        self.assertFalse(self.flow.cleanup_pending(identifier)['archiveCleanupPending'])
        self.assertFalse(archive.exists())
        external=Path(self.temp.name)/'original';external.write_bytes(b'preserve');external.chmod(0o600)
        archive.symlink_to(external)
        with self.assertRaises(ValueError):self.flow.cleanup_pending(identifier)
        self.assertEqual(external.read_bytes(),b'preserve')


class WorkerCleanupTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name).resolve()
        self.home_patch=patch.object(Path,'home',return_value=self.home)
        self.home_patch.start();self.addCleanup(self.home_patch.stop)
        self.identifier='a'*32
        self.folder=transfer_worker.job(self.identifier)
        (self.folder/'export').mkdir(mode=0o700)
        self.archive=self.file(self.folder/'export'/('workspace-'+'b'*32+'.tar.gz'))
        self.incoming=self.file(self.folder/'incoming.tar.gz')
    def file(self,path):
        path.write_bytes(b'fixture');path.chmod(0o600);return path
    def cleanup(self):return transfer_worker.rpc({'op':'cleanup','args':{'transferId':self.identifier}})
    def test_cleanup_removes_only_exact_regular_helper_archives(self):
        temporary=self.file(self.folder/('incoming.'+'c'*12+'.tmp'))
        preserved=[self.file(self.folder/name) for name in ('launch.json','handoff.md.native.json','transfer.json','started.json')]
        preserved.append(self.file(self.folder/'export'/'unrelated-file.txt'))
        workdir=self.home/'.local/share/sessionholic/workspaces'/self.identifier
        workdir.mkdir(parents=True)
        preserved.append(self.file(workdir/'original.txt'))
        result=self.cleanup()
        self.assertEqual(result['removed'],3)
        self.assertFalse(any(path.exists() for path in (self.archive,self.incoming,temporary)))
        self.assertTrue(all(path.exists() for path in preserved))
    def test_busy_operation_never_unlinks_files_in_use(self):
        with transfer_worker.job_operation(self.identifier):
            with self.assertRaisesRegex(ValueError,'사용 중'):self.cleanup()
            self.assertTrue(self.archive.exists());self.assertTrue(self.incoming.exists())
        self.assertEqual(self.cleanup()['removed'],2)
    def test_exact_archive_symlink_is_rejected_and_external_target_preserved(self):
        self.incoming.unlink()
        external=self.file(self.home/'external')
        self.incoming.symlink_to(external)
        with self.assertRaises(ValueError):self.cleanup()
        self.assertEqual(external.read_bytes(),b'fixture')
    def test_export_without_receipt_is_still_cleaned_after_source_verification_failure(self):
        self.assertFalse((self.folder/'export.json').exists())
        self.assertEqual(self.cleanup()['removed'],2)


class RpcOutcomeTest(unittest.TestCase):
    """Explicit helper failures are distinguishable from transport failures."""
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.flow=Transfers(HOSTS,self.temp.name)
    def reply(self,returncode,stdout=b'',stderr=b'',host=HOSTS[1]):
        done=subprocess.CompletedProcess([],returncode,stdout,stderr)
        with patch('transfer.subprocess.run',return_value=done):
            return self.flow.rpc(host,'prepare',{'transferId':'a'*32})
    def test_completed_helper_failure_is_worker_error_with_scrubbed_reason_and_stage(self):
        secret='sk-ant-api03-'+'x'*40
        stdout=json.dumps({'ok':False,'error':'준비 실패 '+secret,'stage':'import'}).encode()
        with self.assertRaises(WorkerError) as raised:self.reply(0,stdout)
        self.assertIsInstance(raised.exception,RuntimeError)
        self.assertEqual(raised.exception.stage,'import')
        self.assertIn('준비 실패',str(raised.exception));self.assertNotIn(secret,str(raised.exception))
        with self.assertRaises(WorkerError) as untagged:self.reply(0,b'{"ok":false,"error":"busy"}')
        self.assertIsNone(untagged.exception.stage)
    def test_ssh_exit_255_is_a_connection_failure_not_a_worker_error(self):
        with self.assertRaisesRegex(RuntimeError,'SSH 연결을 확인') as raised:self.reply(255,b'',b'ssh: connect to host local port 22: Connection refused\n')
        self.assertNotIsInstance(raised.exception,WorkerError)
    def test_other_exit_reports_scrubbed_last_stderr_line(self):
        secret='ghp_'+'a'*36
        stderr=('Traceback (most recent call last):\n  File "x", line 1\nValueError: boom '+secret+'\n').encode()
        with self.assertRaises(RuntimeError) as raised:self.reply(1,b'',stderr)
        self.assertNotIsInstance(raised.exception,WorkerError)
        self.assertTrue(str(raised.exception).startswith('원격 실행 오류: ValueError: boom'))
        self.assertNotIn(secret,str(raised.exception))
        with self.assertRaisesRegex(RuntimeError,'원격 실행 오류: 종료 코드 3'):self.reply(3)
        # A local helper has no SSH layer; 255 is an ordinary exit status there.
        with self.assertRaisesRegex(RuntimeError,'원격 실행 오류') as local:self.reply(255,b'',b'fatal\n',host=HOSTS[0])
        self.assertNotIsInstance(local.exception,WorkerError)
    def test_unreadable_reply_is_not_a_worker_error(self):
        for stdout in (b'not json',b'[]'):
            with self.assertRaisesRegex(RuntimeError,'읽지 못했') as raised:self.reply(0,stdout)
            self.assertNotIsInstance(raised.exception,WorkerError)


class WorkerPrepareStageTest(unittest.TestCase):
    """The helper reports which prepare step failed; pre-bind failures leave nothing behind."""
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name).resolve()
        for context in (patch.object(Path,'home',return_value=self.home),patch('transfer_native.profiles',return_value=[PROFILE])):
            context.start();self.addCleanup(context.stop)
        self.identifier='d'*32
        self.workspaces=self.home/'.local/share/sessionholic/workspaces'
    def main(self,args=None):
        request={'op':'prepare','args':{'transferId':self.identifier,'sha256':'e'*64,'metadata':{},'messages':[],
                 'source':{},'target':{'account':PROFILE['id'],'agent':'codex','host':'remote'},**(args or {})}}
        output=io.StringIO()
        stdin=io.TextIOWrapper(io.BytesIO(json.dumps(request).encode()))
        with patch.object(sys,'argv',['worker.pyz']),patch.object(sys,'stdin',stdin),contextlib.redirect_stdout(output):
            transfer_worker.main()
        return json.loads(output.getvalue())
    def imported(self,*args):
        project=self.workspaces/self.identifier/'project';project.mkdir(parents=True)
        return {'cwd':str(project),'root':str(project)}
    def test_validate_and_import_failures_are_tagged(self):
        reply=self.main({'target':{'account':'codex:.codex-missing','agent':'codex','host':'remote'}})
        self.assertEqual((reply['ok'],reply['stage']),(False,'validate'))
        reply=self.main()
        self.assertEqual((reply['ok'],reply['stage']),(False,'import'))
        self.assertIn('번들',reply['error'])
    def test_build_failure_is_tagged_and_discards_the_fresh_import(self):
        with patch('transfer_workspace.import_workspace',side_effect=self.imported),\
             patch('launch.build_transferred_launch',side_effect=ValueError('이 호스트에 native CLI가 없습니다.')):
            reply=self.main()
        self.assertEqual((reply['ok'],reply['stage']),(False,'build'))
        self.assertIn('native CLI',reply['error'])
        self.assertFalse((self.workspaces/self.identifier).exists())
        self.assertTrue(self.workspaces.is_dir())
    def test_app_server_start_failure_is_a_build_failure_and_discards_the_import(self):
        spec={'mode':'transfer','argv':['/fixture/codex','prompt'],'cwd':'/fixture','env':{}}
        with patch('transfer_workspace.import_workspace',side_effect=self.imported),\
             patch('launch.build_transferred_launch',return_value=spec),\
             patch('managed_launch.app_server_running',return_value=False),\
             patch('managed_launch.bind') as bind:
            reply=self.main()
        self.assertEqual((reply['ok'],reply['stage']),(False,'build'))
        self.assertIn('앱 서버를 시작하지 못했습니다',reply['error'])
        bind.assert_not_called()
        self.assertFalse((self.workspaces/self.identifier).exists())
    def test_bind_failure_is_tagged_and_keeps_the_import(self):
        spec={'mode':'transfer','argv':['/fixture/codex','prompt'],'cwd':'/fixture','env':{}}
        with patch('transfer_workspace.import_workspace',side_effect=self.imported),\
             patch('launch.build_transferred_launch',return_value=spec),\
             patch('managed_launch.ensure_app_server',return_value=False),\
             patch('managed_launch.bind',side_effect=RuntimeError('fixture native thread result unknown')):
            reply=self.main()
        self.assertEqual((reply['ok'],reply['stage']),(False,'bind'))
        self.assertTrue((self.workspaces/self.identifier/'project').is_dir())
        self.assertFalse((transfer_worker.job(self.identifier)/'launch.json').exists())
    def test_existing_launch_receipt_is_never_reported_as_pre_bind(self):
        transfer_worker.save(transfer_worker.job(self.identifier)/'launch.json',{'argv':['/fixture']})
        reply=self.main()
        self.assertEqual((reply['ok'],reply['stage']),(False,'prepared'))
        self.assertNotIn(reply['stage'],('validate','import','build'))


class RuntimeInstallTest(unittest.TestCase):
    """The helper archive is reproducible and installed atomically on the host."""
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name).resolve()
        env=patch.dict(os.environ,{'HOME':str(self.home)});env.start();self.addCleanup(env.stop)
        self.host={'name':'self','label':'이 기기','local':True}
        self.flow=Transfers([self.host],self.home/'board-state')
        self.root=self.home/'.local/state/sessionholic-transfer-runtime'
    def status(self):
        return self.flow.rpc(self.host,'status',{'transferId':'f'*32},timeout=30)
    def test_same_sources_produce_the_same_runtime_sha_at_any_time(self):
        first=Transfers([],self.home/'one').runtime()
        with patch('time.time',return_value=time.time()+10**8):
            second=Transfers([],self.home/'two').runtime()
        self.assertEqual(first['sha256'],second['sha256'])
        archive=zipfile.ZipFile(io.BytesIO(base64.b64decode(first['runtime'])))
        self.assertEqual({info.date_time for info in archive.infolist()},{(1980,1,1,0,0,0)})
        self.assertIn('__main__.py',archive.namelist())
    def test_helper_is_reused_reinstalled_when_corrupt_and_stale_versions_removed(self):
        self.assertEqual(self.status(),{'prepared':False,'started':False})
        current=self.root/('worker-'+self.flow.runtime()['sha256']+'.pyz')
        self.assertEqual(self.flow.runtime_paths['self'],str(current))
        self.status()
        # The archive and the folder it is unpacked to (the call runs from there).
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),[current.name[:-4],current.name])
        current.write_bytes(b'corrupt helper')
        self.assertEqual(self.status(),{'prepared':False,'started':False})
        self.assertEqual(hashlib.sha256(current.read_bytes()).hexdigest(),self.flow.runtime()['sha256'])
        current.unlink();current.symlink_to(self.home/'elsewhere.pyz')
        self.status()
        self.assertFalse(current.is_symlink())
        self.assertEqual(current.stat().st_mode&0o777,0o600)
        stale,fresh=self.root/('worker-'+'0'*64+'.pyz'),self.root/('worker-'+'1'*64+'.pyz')
        leftover=self.root/('.worker-'+'2'*64+'.'+'3'*12+'.tmp')
        unrelated=self.root/'notes.txt'
        for path in (stale,fresh,leftover,unrelated):
            path.write_bytes(b'fixture');path.chmod(0o600)
        old=time.time()-3*86400
        for path in (stale,leftover,unrelated):os.utime(path,(old,old))
        self.status()
        self.assertFalse(stale.exists());self.assertFalse(leftover.exists())
        self.assertTrue(fresh.exists());self.assertTrue(unrelated.exists());self.assertTrue(current.exists())
    def recorded(self):
        """Run real bootstrap processes while recording whether each one carried the helper."""
        sent,real=[],subprocess.run
        def run(*args,**kwargs):
            sent.append('runtime' in json.loads(kwargs['input']))
            return real(*args,**kwargs)
        return sent,patch('transfer.subprocess.run',side_effect=run)
    def test_helper_written_by_the_previous_bootstrap_is_reused(self):
        # An earlier board wrote worker-<sha>.pyz directly with O_EXCL; the same bytes are accepted as is.
        sha=self.flow.runtime()['sha256']
        self.root.mkdir(parents=True,mode=0o700)
        current=self.root/('worker-'+sha+'.pyz')
        current.write_bytes(base64.b64decode(self.flow.runtime()['runtime']));current.chmod(0o600)
        before=current.stat().st_ino
        sent,recording=self.recorded()
        with recording:
            self.assertEqual(self.status(),{'prepared':False,'started':False})
        self.assertEqual(sent,[False])
        self.assertEqual(current.stat().st_ino,before)
    def test_installed_helper_is_reached_with_its_sha_only(self):
        sent,recording=self.recorded()
        with recording:
            # A fresh host is asked with the SHA first, answers need-runtime, then gets the archive.
            self.assertEqual(self.status(),{'prepared':False,'started':False})
            self.assertEqual(sent,[False,True])
            self.assertIs(self.flow.runtime_installed['self'],True)
            del sent[:]
            self.assertEqual(self.status(),{'prepared':False,'started':False})
            self.assertEqual(sent,[False])
            # Another coordinator process (a restart) finds the installed helper by SHA alone.
            restarted=Transfers([self.host],self.home/'board-state')
            self.assertEqual(restarted.rpc(self.host,'status',{'transferId':'f'*32}),{'prepared':False,'started':False})
            self.assertEqual(sent,[False,False])
            # A helper removed on the host is reinstalled after one explicit need-runtime reply.
            current=self.root/('worker-'+self.flow.runtime()['sha256']+'.pyz')
            current.unlink();del sent[:]
            self.status()
            self.assertEqual(sent,[False,True])
            self.assertEqual(hashlib.sha256(current.read_bytes()).hexdigest(),self.flow.runtime()['sha256'])
    def test_sha_only_bootstrap_never_runs_or_installs_a_missing_helper(self):
        runtime=self.flow.runtime()
        payload={'sha256':runtime['sha256'],'request':{'op':'status','args':{'transferId':'f'*32}}}
        done=subprocess.run([sys.executable,'-I','-c',transfer.BOOTSTRAP],input=json.dumps(payload).encode(),
                            capture_output=True,timeout=30)
        self.assertEqual(done.returncode,0)
        self.assertEqual(json.loads(done.stdout),{'ok':False,'needRuntime':True,'sha256':runtime['sha256']})
        self.assertEqual(list(self.root.iterdir()),[])
        # A runtime that does not match its SHA is still refused before anything is written.
        payload.update(runtime=base64.b64encode(b'not the helper').decode())
        done=subprocess.run([sys.executable,'-I','-c',transfer.BOOTSTRAP],input=json.dumps(payload).encode(),
                            capture_output=True,timeout=30)
        self.assertNotEqual(done.returncode,0)
        self.assertEqual(list(self.root.iterdir()),[])
    def folder(self):
        return self.root/('worker-'+self.flow.runtime()['sha256'])
    def bootstrap(self,full=True,job='f'*32):
        runtime=self.flow.runtime()
        payload={'sha256':runtime['sha256'],'request':{'op':'status','args':{'transferId':job}}}
        if full:payload['runtime']=runtime['runtime']
        done=subprocess.run([sys.executable,'-I','-c',transfer.BOOTSTRAP],input=json.dumps(payload).encode(),
                            capture_output=True,timeout=60)
        self.assertEqual(done.returncode,0,done.stderr.decode())
        return json.loads(done.stdout)
    def test_helper_runs_from_its_unpacked_folder_with_the_board_names(self):
        # The host names another instance file: the helper still uses the board's names.
        decoy=self.home/'decoy.json'
        decoy.write_text(json.dumps({'version':1,'remote':{'transfersDir':'.local/state/decoy-transfers'}}))
        decoy.chmod(0o600)
        with patch.dict(os.environ,{'SESSIONHOLIC_INSTANCE':str(decoy)}):
            for _ in range(2):self.assertEqual(self.status(),{'prepared':False,'started':False})
        current=self.root/('worker-'+self.flow.runtime()['sha256']+'.pyz')
        # The archive stays the helper's path (terminal steps run it).
        self.assertEqual(self.flow.runtime_paths['self'],str(current))
        archive=zipfile.ZipFile(io.BytesIO(base64.b64decode(self.flow.runtime()['runtime'])))
        for name in archive.namelist():
            self.assertEqual((self.folder()/name).read_bytes(),archive.read(name))
        self.assertEqual(stat.S_IMODE(self.folder().stat().st_mode),0o700)
        # Compiled modules are kept next to the sources, also where Python writes none by default.
        tag=sys.implementation.cache_tag
        for module in ('transfer_worker','instance','collector'):
            self.assertTrue((self.folder()/'__pycache__'/(module+'.'+tag+'.pyc')).is_file(),module)
        self.assertTrue((self.home/'.local/state/sessionholic-transfers'/('f'*32)).is_dir())
        self.assertFalse((self.home/'.local/state/decoy-transfers').exists())
    def test_archive_is_hashed_again_only_when_it_changed_and_marked_used_hourly(self):
        self.bootstrap()
        current=self.root/('worker-'+self.flow.runtime()['sha256']+'.pyz')
        info=current.stat()
        self.assertEqual((self.folder()/'.verified').read_text(),'%d %d %d'%(info.st_ino,info.st_size,info.st_mtime_ns))
        # Same inode, size and mtime as recorded: taken as checked, never hashed or replaced.
        original=current.read_bytes()
        with open(current,'r+b') as out:out.write(b'x'*len(original))
        os.utime(current,ns=(info.st_atime_ns,info.st_mtime_ns))
        self.assertEqual(self.bootstrap(full=False)['result'],{'prepared':False,'started':False})
        self.assertEqual(current.read_bytes(),b'x'*len(original))
        # A changed mtime is checked again: this copy is no longer the helper and is replaced.
        os.utime(current,(info.st_atime,info.st_mtime+1))
        self.assertEqual(self.bootstrap(full=False),{'ok':False,'needRuntime':True,'sha256':self.flow.runtime()['sha256']})
        self.bootstrap()
        self.assertEqual(current.read_bytes(),original)
        # Unused for over an hour and unchanged since its check: not hashed again, but touched
        # (another version's sweep keeps it) and recorded again.
        with open(current,'r+b') as out:out.write(b'x'*len(original))
        hours=time.time()-2*3600
        os.utime(current,(hours,hours))
        info=current.stat()
        (self.folder()/'.verified').write_text('%d %d %d'%(info.st_ino,info.st_size,info.st_mtime_ns))
        self.assertEqual(self.bootstrap(full=False)['result'],{'prepared':False,'started':False})
        self.assertEqual(current.read_bytes(),b'x'*len(original))
        info=current.stat()
        self.assertGreater(info.st_mtime,time.time()-600)
        self.assertEqual((self.folder()/'.verified').read_text(),'%d %d %d'%(info.st_ino,info.st_size,info.st_mtime_ns))
    def test_first_calls_racing_each_unpack_and_leave_one_whole_folder(self):
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            # Separate transfers: one transfer's status takes its own lock.
            replies=list(pool.map(lambda n:self.bootstrap(job=str(n)*32),range(4)))
        self.assertEqual([reply['result'] for reply in replies],[{'prepared':False,'started':False}]*4)
        sha=self.flow.runtime()['sha256']
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),['worker-'+sha,'worker-'+sha+'.pyz'])
        archive=zipfile.ZipFile(io.BytesIO(base64.b64decode(self.flow.runtime()['runtime'])))
        self.assertTrue(set(archive.namelist())<={p.name for p in self.folder().iterdir()})
    def test_a_folder_missing_a_module_is_unpacked_again(self):
        self.bootstrap()
        (self.folder()/'launcher_programs.py').unlink()
        (self.folder()/'.verified').unlink()
        self.assertEqual(self.bootstrap(full=False)['result'],{'prepared':False,'started':False})
        self.assertTrue((self.folder()/'launcher_programs.py').is_file())
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith('.')],[])
    @unittest.skipIf(os.getuid()==0,'root reads any file')
    def test_a_folder_that_cannot_be_used_falls_back_to_the_archive(self):
        self.bootstrap()
        (self.folder()/'instance.json').chmod(0)
        self.addCleanup((self.folder()/'instance.json').chmod,0o600)
        reply=self.bootstrap(full=False)
        self.assertEqual(reply['result'],{'prepared':False,'started':False})
        self.assertTrue(reply['runtime'].endswith('.pyz'))
    def test_other_versions_folders_go_with_their_archives(self):
        self.root.mkdir(parents=True,mode=0o700)
        gone,kept=self.root/('worker-'+'0'*64),self.root/('worker-'+'1'*64)
        busy,left=self.root/('.worker-'+'2'*64+'.'+'3'*12+'.dir'),self.root/('.worker-'+'4'*64+'.'+'5'*12+'.dir')
        for folder in (gone,kept,busy,left):
            folder.mkdir(mode=0o700);(folder/'module.py').write_text('x=1\n')
        (self.root/('worker-'+'1'*64+'.pyz')).write_bytes(b'fixture')
        old=time.time()-3*86400
        os.utime(left,(old,old))
        self.bootstrap()
        self.assertFalse(gone.exists());self.assertFalse(left.exists())
        self.assertTrue(kept.is_dir());self.assertTrue(busy.is_dir())
        self.assertTrue(self.folder().is_dir())


class RuntimeMemoryTest(unittest.TestCase):
    """Per-host memory of the installed helper decides whether the archive is sent."""
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.flow=Transfers(HOSTS,self.temp.name)
        self.sha=self.flow.runtime()['sha256']
        self.sent,self.replies=[],[]
        def run(command,input=None,**kwargs):
            payload=json.loads(input)
            self.assertEqual(payload['sha256'],self.sha)
            self.sent.append(('runtime' in payload,command[command.index('--')+1] if '--' in command else 'local'))
            reply=self.replies.pop(0)
            if isinstance(reply,Exception):raise reply
            return subprocess.CompletedProcess(command,0,json.dumps(reply).encode(),b'')
        patcher=patch('transfer.subprocess.run',side_effect=run);patcher.start();self.addCleanup(patcher.stop)
    def ok(self,result=None):
        return {'ok':True,'result':result or {},'runtime':'/fixture/worker-'+self.sha+'.pyz'}
    def need(self):
        return {'ok':False,'needRuntime':True,'sha256':self.sha}
    def test_need_runtime_resends_the_archive_once_and_remembers_the_host(self):
        remote=HOSTS[1]
        self.replies=[self.need(),self.ok({'step':1}),self.ok({'step':2})]
        self.assertEqual(self.flow.rpc(remote,'status',{}),{'step':1})
        self.assertEqual(self.flow.rpc(remote,'status',{}),{'step':2})
        self.assertEqual(self.sent,[(False,'local'),(True,'local'),(False,'local')])
        self.assertEqual(self.flow.runtime_installed,{'local':True})
        # Memory is per host: another host starts with its own SHA-first probe.
        self.replies=[self.ok()]
        self.flow.rpc(HOSTS[0],'status',{})
        self.assertEqual(self.sent[-1],(False,'local'))
        self.assertEqual(self.flow.runtime_installed,{'local':True,'remote':True})
    def test_need_runtime_forgets_the_install_until_a_full_copy_is_confirmed(self):
        remote=HOSTS[1]
        self.replies=[self.ok(),self.need(),RuntimeError('fixture transport')]
        self.flow.rpc(remote,'status',{})
        with self.assertRaisesRegex(RuntimeError,'fixture transport'):
            self.flow.rpc(remote,'status',{})
        self.assertIs(self.flow.runtime_installed['local'],False)
        # Known to be missing: the next call sends the archive at once, without another probe.
        self.replies=[self.ok({'again':True})]
        self.assertEqual(self.flow.rpc(remote,'status',{}),{'again':True})
        self.assertEqual(self.sent,[(False,'local'),(False,'local'),(True,'local'),(True,'local')])
        self.assertIs(self.flow.runtime_installed['local'],True)
    def test_need_runtime_for_another_sha_or_after_a_full_copy_is_an_error(self):
        remote=HOSTS[1]
        self.replies=[{'ok':False,'needRuntime':True,'sha256':'0'*64}]
        with self.assertRaises(WorkerError):
            self.flow.rpc(remote,'status',{})
        self.replies=[self.need(),self.need()]
        with self.assertRaisesRegex(RuntimeError,'도우미를 설치하지 못했습니다'):
            self.flow.rpc(remote,'status',{})
        self.assertEqual(self.sent[-2:],[(False,'local'),(True,'local')])


class SshReuseTest(unittest.TestCase):
    def setUp(self):
        # macOS limits socket paths to 104 bytes, so the reusable case needs a short base.
        self.base=Path(tempfile.mkdtemp(prefix='sh',dir='/tmp'))
        self.addCleanup(shutil.rmtree,self.base,True)
    def options(self,command):
        return [command[index+1] for index,value in enumerate(command[:-2]) if value=='-o']
    def test_private_control_socket_is_shared_by_rpc_but_not_by_terminals(self):
        flow=Transfers(HOSTS,self.base)
        command=flow.command(HOSTS[1],['-I','/fixture/worker.pyz','status','f'*32])
        options=self.options(command)
        self.assertIn('ControlMaster=auto',options);self.assertIn('ControlPersist=60',options)
        self.assertIn('ControlPath='+str(self.base/'ssh'/'cm-%C'),options)
        self.assertLess(command.index('ControlPath='+str(self.base/'ssh'/'cm-%C')),command.index('--'))
        # A terminal keeps its own connection, so one dropped connection never ends the others,
        # and it outlasts a short sleep of the host (15 s x 8) instead of collection's 15 s.
        terminals=[flow.command(HOSTS[1],['-I','/fixture/worker.pyz','exec','f'*32],tty=True),
                   flow._windows_ssh({**HOSTS[1],'platform':'windows'},'Write-Output fixture')]
        for command in terminals:
            options=self.options(command)
            self.assertEqual(command[1],'-tt')
            self.assertIn('ControlMaster=no',options);self.assertIn('ControlPath=none',options)
            self.assertNotIn('ControlMaster=auto',options)
            self.assertIn('ServerAliveInterval=15',options);self.assertIn('ServerAliveCountMax=8',options)
            self.assertIn('BatchMode=yes',options)
            self.assertLess(command.index('-o'),command.index('--'))
        self.assertEqual((self.base/'ssh').stat().st_mode&0o777,0o700)
        (self.base/'ssh').chmod(0o755)
        flow.command(HOSTS[1],['x'])
        self.assertEqual((self.base/'ssh').stat().st_mode&0o777,0o700)
        self.assertEqual(flow.command(HOSTS[0],['x']),[sys.executable,'x'])
    def test_control_socket_is_omitted_when_unsafe_or_missing(self):
        missing=self.base/'missing'
        linked=self.base/'linked';linked.mkdir();(linked/'ssh').symlink_to(self.base)
        for base in (missing,linked):
            with self.subTest(base=base.name[:8]):
                command=Transfers(HOSTS,base).command(HOSTS[1],['x'])
                self.assertFalse(any(value.startswith('Control') for value in self.options(command)))
                self.assertIn('BatchMode=yes',self.options(command))
        self.assertFalse(missing.exists())
    def test_long_state_paths_share_the_collection_fallback_socket_folder(self):
        import server
        long_base=self.base/('d'*60);long_base.mkdir()
        with patch.object(server,'SSH_FALLBACK_ROOT',self.base):
            options=self.options(Transfers(HOSTS,long_base).command(HOSTS[1],['x']))
        fallback=self.base/('sessionholic-%d'%os.getuid())
        self.assertIn('ControlPath='+str(fallback/'cm-%C'),options)
        self.assertEqual(fallback.stat().st_mode&0o777,0o700)
        self.assertFalse((long_base/'ssh').exists())


# Another agent or account on the same remote host (remote handoff). The board plans with
# names only, the remote helper stages (validate, build, bind) with its own rules, and the
# terminal runs the helper's `handoff <token>` step. HOME is a temporary folder; app-servers,
# CLIs and SSH are fixtures. No agent or model is started.
HANDOFF_CONFIG = {
    'version': 2,
    'environments': {
        'default': {'label': 'Standard'},
        'private': {'label': 'Private', 'variables': {'GIT_CONFIG_NOSYSTEM': '1'}},
    },
    'profileRules': [{'agent': 'codex', 'homePrefix': '.codex-private', 'environment': 'private'}],
    'projects': [{'id': 'private', 'label': 'Private', 'root': 'Private', 'match': 'component',
                  'environment': 'private'}],
}
CLAUDE_SOURCE = {'host': 'air', 'agent': 'claude', 'id': 'claude-agent-0001', 'home': '.claude',
                 'sessionId': '0f9c3a52-1b7e-4c1a-9d6e-5a4b3c2d1e0f', 'kind': 'interactive', 'phase': 'idle'}
CODEX_SOURCE = {'host': 'air', 'agent': 'codex', 'id': '019aaaaa-0000-7000-8000-000000000001',
                'home': '.codex', 'phase': 'idle'}
HANDOFF_MESSAGES = [{'role': 'user', 'text': '이 작업을 이어서 진행해 주세요.'},
            {'role': 'assistant', 'text': '테스트를 추가했습니다.'}]
NATIVE_ID = '019bbbbb-0000-7000-8000-000000000002'
HANDOFF_ROUTE = 'c' * 64


def file_mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class RemoteHandoffHome(unittest.TestCase):
    """A fake remote HOME with two Codex homes, Claude and fixture binaries that never run."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir='/tmp', prefix='sh-handoff-')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        config = self.home / '.config/sessionholic/config.json'
        config.parent.mkdir(parents=True, mode=0o700)
        config.write_text(json.dumps(HANDOFF_CONFIG))
        for key in ('.codex', '.codex-private'):
            (self.home / key).mkdir()
            (self.home / key / 'auth.json').write_text('fixture-only-never-read')
        (self.home / '.claude').mkdir()
        binaries = self.home / '.local/bin'
        binaries.mkdir(parents=True)
        for name in ('claude', 'codex'):
            (binaries / name).write_text('#!/bin/sh\nexit 1\n')
            (binaries / name).chmod(0o700)
        self.work = self.home / 'Work/project'
        self.work.mkdir(parents=True)
        self.private = self.home / 'Private/notes'
        self.private.mkdir(parents=True)
        self.native_calls = []
        test = self

        class Native:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def call(self, method, params):
                test.native_calls.append(method)
                if method == 'thread/start':
                    return {'thread': {'id': NATIVE_ID, 'cwd': params['cwd']}}
                if method == 'thread/read':
                    return {'thread': {'id': NATIVE_ID, 'turns': [{'id': 'fixture-turn'}]}}
                return {'turn': {'id': 'fixture-turn'}}
        self.socket = patch('transfer_native._socket_path', return_value=self.home / 'fixture.sock')
        # Only the fixture binaries: an installed CLI on this machine is never chosen.
        fixture = lambda agent, home: str(home / '.local/bin' / agent) if (home / '.local/bin' / agent).exists() else None
        for patcher in (patch.dict(os.environ, {'HOME': str(self.home)}),
                        patch.object(collector, 'HOME', self.home),
                        patch.object(launch, '_binary', side_effect=fixture),
                        self.socket,
                        # The native client and daemon are fixtures here. The real
                        # listening/refused socket distinction is tested in test_offline_codex.
                        patch('collector.daemon_socket_state', return_value='ready'),
                        patch('native_chat._client', side_effect=lambda *a, **kw: Native())):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.handoffs = self.home / '.local/state/sessionholic-transfers/handoffs'

    def args(self, source=CLAUDE_SOURCE, account='codex:.codex', agent='codex', request='request-0001',
             cwd=None, messages=HANDOFF_MESSAGES):
        return {'source': {**source, 'cwd': str(cwd or self.work)},
                'target': {'host': source['host'], 'agent': agent, 'account': account},
                'messages': messages, 'requestId': request, 'routeKey': HANDOFF_ROUTE}

    def stage(self, **kwargs):
        return transfer_worker.rpc({'op': 'stage_handoff', 'args': self.args(**kwargs)})

    def refused(self, **kwargs):
        with self.assertRaises(ValueError) as caught:
            self.stage(**kwargs)
        return caught.exception


class StageHandoffTest(RemoteHandoffHome):
    def test_profile_stages_only_once_and_keeps_launch_private(self):
        source = {**CLAUDE_SOURCE, 'cwd': str(self.work)}
        request = {'source': source, 'model': 'sonnet', 'effort': 'high', 'prompt': 'synthetic task', 'requestId': 'profile-request-1'}
        spec = {'mode': 'profile', 'argv': [str(self.home / '.local/bin/claude'), 'synthetic task'],
                'cwd': str(self.work), 'env': {}, 'nativeSource': {'host': 'air', 'agent': 'claude',
                    'home': '.claude', 'id': NATIVE_ID, 'sessionId': NATIVE_ID, 'kind': 'interactive', 'cwd': str(self.work)}}
        with patch('launch.build_profile_launch', return_value=(spec, {'agent': 'claude', 'home': '.claude'})), \
             patch('managed_launch.bind', return_value=spec), patch('managed_launch.ensure_app_server'):
            result = transfer_worker.rpc({'op': 'stage_profile', 'args': request})
            self.assertEqual(result['nativeSource']['id'], NATIVE_ID)
            path = transfer_worker.handoff_root() / transfer_worker.handoff_token(request['requestId']) / 'launch.json'
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text())['argv'][-1], 'synthetic task')
            with self.assertRaises(ValueError): transfer_worker.rpc({'op': 'stage_profile', 'args': request})
    def test_stage_writes_private_launch_and_binds_the_first_input_once(self):
        result = self.stage()
        token = transfer_worker.handoff_token('request-0001')
        self.assertEqual(result['token'], token)
        self.assertEqual(result['cwd'], str(self.work))
        self.assertEqual(result['connectionMode'], 'attach')
        self.assertEqual(result['nativeSource'], {'host': 'air', 'agent': 'codex', 'home': '.codex',
                                                  'cwd': str(self.work), 'id': NATIVE_ID})
        self.assertEqual(self.native_calls.count('thread/start'), 1)
        self.assertEqual(self.native_calls.count('turn/start'), 1)
        folder = self.handoffs / token
        for path in (self.handoffs, folder):
            self.assertEqual(file_mode(path), 0o700, path)
        launch_file = folder / 'launch.json'
        document = next(folder.glob('handoff-*.md'))
        receipt = self.handoffs / 'native-launches' / (HANDOFF_ROUTE + '.json')
        for path in (launch_file, document, receipt):
            self.assertEqual(file_mode(path), 0o600, path)
        saved = json.loads(launch_file.read_text())
        self.assertEqual(saved['requestId'], 'request-0001')
        self.assertEqual(saved['source']['sessionId'], CLAUDE_SOURCE['sessionId'])
        self.assertEqual(saved['target'], {'host': 'air', 'agent': 'codex', 'account': 'codex:.codex'})
        self.assertEqual(saved['argv'][0], str(self.home / '.local/bin/codex'))
        self.assertEqual(saved['argv'][1:3], ['resume', NATIVE_ID])
        self.assertEqual(saved['env']['CODEX_HOME'], str(self.home / '.codex'))
        self.assertEqual(saved['handoffPath'], str(document))
        self.assertIn('이 작업을 이어서 진행해 주세요.', document.read_text())

    def test_same_request_is_processed_once(self):
        self.stage()
        error = self.refused()
        self.assertEqual(error.transfer_stage, 'prepared')
        self.assertIn('이미 처리한 인계 요청', str(error))
        self.assertEqual(self.native_calls.count('turn/start'), 1)
        self.assertEqual(len(list((self.handoffs / transfer_worker.handoff_token('request-0001')).glob('handoff-*.md'))), 1)

    def test_a_new_request_on_an_unattached_route_reopens_its_thread_without_resending(self):
        self.stage()
        again = self.stage(request='request-0002')
        self.assertEqual(again['nativeSource']['id'], NATIVE_ID)
        self.assertEqual(self.native_calls.count('turn/start'), 1)

    def test_remote_boundary_is_decided_again_with_the_host_rules(self):
        # The board's estimate may differ; the host resolves the real folder and refuses.
        error = self.refused(cwd=self.private)
        self.assertEqual(error.transfer_stage, 'validate')
        self.assertIn('경계', str(error))
        self.assertEqual(self.native_calls, [])
        folder = self.handoffs / transfer_worker.handoff_token('request-0001')
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ['.operation.lock'])
        allowed = self.stage(cwd=self.private, account='codex:.codex-private', request='request-0003')
        self.assertEqual(allowed['nativeSource']['home'], '.codex-private')

    def test_missing_or_unavailable_profile_is_refused_before_anything_starts(self):
        self.assertEqual(self.refused(account='codex:.codex-none').transfer_stage, 'validate')
        (self.home / '.codex-private/auth.json').unlink()
        error = self.refused(cwd=self.private, account='codex:.codex-private', request='request-0004')
        self.assertEqual(error.transfer_stage, 'validate')
        self.assertIn('로그인 파일', str(error))
        self.assertEqual(self.native_calls, [])

    def fixture_daemon(self):
        """A fixture `codex` whose only command is `app-server daemon start`: it records the
        variables it ran with and leaves a socket file where the real daemon publishes one."""
        codex = self.home / '.local/bin/codex'
        codex.write_text('#!%s -I\n' % sys.executable + (
            'import json, os, socket, sys\n'
            'if sys.argv[1:] != ["app-server", "daemon", "start"]: sys.exit(1)\n'
            'home = os.environ["CODEX_HOME"]\n'
            'with open(os.path.join(os.environ["HOME"], "daemon-starts.jsonl"), "a") as out:\n'
            '    out.write(json.dumps({"home": home, "nosystem": os.environ.get("GIT_CONFIG_NOSYSTEM"),\n'
            '                          "cwd": os.getcwd()}) + "\\n")\n'
            'folder = os.path.join(home, "app-server-control")\n'
            'os.makedirs(folder, mode=0o700, exist_ok=True)\n'
            'socket.socket(socket.AF_UNIX).bind(os.path.join(folder, "app-server-control.sock"))\n'
            'print(json.dumps({"status": "started"}))\n'))
        codex.chmod(0o700)
        return self.home / 'daemon-starts.jsonl'

    def test_codex_target_without_app_server_starts_it_in_the_target_environment(self):
        starts = self.fixture_daemon()
        self.socket.stop()
        try:
            request = {'source': {**CLAUDE_SOURCE, 'cwd': str(self.private)},
                       'target': {'agent': 'codex', 'account': 'codex:.codex-private'}}
            summary = transfer_worker.check_handoff(request)
            # The check only reports it; nothing runs.
            self.assertEqual(summary['appServer'], 'start')
            self.assertFalse(starts.exists())
            result = self.stage(cwd=self.private, account='codex:.codex-private')
            self.stage(cwd=self.private, account='codex:.codex-private', request='request-0002')
        finally:
            self.socket.start()
        self.assertEqual(result['nativeSource']['home'], '.codex-private')
        # Started once, with the target home and its environment's variables, from that home.
        home = str(self.home / '.codex-private')
        self.assertEqual([json.loads(line) for line in starts.read_text().splitlines()],
                         [{'home': home, 'nosystem': '1', 'cwd': home}])
        # The same route reopens its unattached thread: the first prompt was sent once.
        self.assertEqual(self.native_calls.count('turn/start'), 1)

    def test_codex_target_whose_app_server_cannot_start_is_refused_before_bind(self):
        self.socket.stop()
        try:
            error = self.refused()
        finally:
            self.socket.start()
        self.assertEqual(error.transfer_stage, 'build')
        self.assertIn('앱 서버를 시작하지 못했습니다', str(error))
        self.assertEqual(self.native_calls, [])
        folder = self.handoffs / transfer_worker.handoff_token('request-0001')
        self.assertFalse((folder / 'launch.json').exists())

    def test_same_account_and_other_hosts_are_not_staged(self):
        error = self.refused(source=CODEX_SOURCE, account='codex:.codex')
        self.assertIn('기존 세션 연결', str(error))
        args = self.args()
        args['target']['host'] = 'other'
        with self.assertRaisesRegex(ValueError, '같은 기기'):
            transfer_worker.rpc({'op': 'stage_handoff', 'args': args})

    def test_working_source_and_empty_conversation_are_refused_at_build(self):
        error = self.refused(source={**CLAUDE_SOURCE, 'phase': 'working'})
        self.assertEqual(error.transfer_stage, 'build')
        error = self.refused(messages=[], request='request-0005')
        self.assertEqual(error.transfer_stage, 'build')
        self.assertEqual(self.native_calls, [])

    def test_request_identifiers_are_validated(self):
        args = self.args()
        args['routeKey'] = '../x'
        with self.assertRaisesRegex(ValueError, '경로 식별자'):
            transfer_worker.rpc({'op': 'stage_handoff', 'args': args})
        with self.assertRaisesRegex(ValueError, '요청 식별자'):
            self.stage(request='bad id')

    def test_handoff_document_has_the_same_meaning_as_a_local_handoff(self):
        # Same source, target and messages: the board's own build_launch writes the same text.
        for source, agent, account in ((CODEX_SOURCE, 'claude', 'claude:default'),
                                       (CLAUDE_SOURCE, 'codex', 'codex:.codex')):
            request = 'request-' + agent
            self.stage(source=source, agent=agent, account=account, request=request)
            staged = next((self.handoffs / transfer_worker.handoff_token(request)).glob('handoff-*.md'))
            profile = next(p for p in launch.discover_profiles() if p['id'] == account)
            local = launch.build_launch({**source, 'cwd': str(self.work)}, {**profile, 'host': 'air'},
                                        HANDOFF_MESSAGES, self.home / ('board-' + agent))
            self.assertEqual(staged.read_text(), Path(local['handoffPath']).read_text())
            self.assertEqual(local['mode'], 'handoff')


class HandoffStepTest(RemoteHandoffHome):
    def setUp(self):
        super().setUp()
        self.result = self.stage()
        self.token = self.result['token']
        self.folder = self.handoffs / self.token

    @contextmanager
    def no_exec(self):
        with patch('transfer_worker.os.execve') as execve, patch('transfer_worker.os.chdir') as chdir:
            yield execve, chdir

    def main(self, *args, stdin=''):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.object(sys, 'stdin', io.StringIO(stdin)), \
                patch.object(sys, 'argv', ['worker.pyz', 'handoff'] + list(args)):
            try:
                transfer_worker.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_handoff_step_consumes_the_launch_and_execs_once(self):
        saved = json.loads((self.folder / 'launch.json').read_text())
        with self.no_exec() as (execve, chdir):
            code, out, err = self.main(self.token)
        self.assertEqual((code, out, err), (0, '', ''))
        chdir.assert_called_once_with(str(self.work))
        execve.assert_called_once_with(saved['argv'][0], saved['argv'], saved['env'])
        self.assertFalse((self.folder / 'launch.json').exists())
        self.assertEqual(file_mode(self.folder / 'started.json'), 0o600)
        receipt = json.loads((self.handoffs / 'native-launches' / (HANDOFF_ROUTE + '.json')).read_text())
        self.assertEqual(receipt['terminalId'], 'handoff-' + self.token)
        with self.no_exec() as (execve, _):
            code, out, err = self.main(self.token)
        execve.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn('원격 인계를 시작하지 못했습니다. 이미 실행한 인계입니다.', err)
        # After the step, a new request on this route starts a new native thread.
        self.stage(request='request-0009')
        self.assertEqual(self.native_calls.count('turn/start'), 2)

    def test_failures_print_a_korean_reason_without_values(self):
        with self.no_exec() as (execve, _):
            code, out, err = self.main('f' * 32)
            self.assertEqual(code, 1)
            self.assertIn('준비된 인계를 찾지 못했습니다', err)
            code, _, err = self.main('../escape')
            self.assertEqual(code, 1)
            self.assertIn('인계 식별자가 올바르지 않습니다', err)
            (self.home / '.local/bin/codex').unlink()
            code, _, err = self.main(self.token)
        execve.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn('대상 CLI 실행 파일을 찾지 못했습니다', err)
        self.assertTrue((self.folder / 'launch.json').exists())
        self.assertFalse((self.folder / 'started.json').exists())

    def test_check_mode_reports_names_only_and_runs_nothing(self):
        saved = json.loads((self.folder / 'launch.json').read_text())
        with self.no_exec() as (execve, chdir):
            code, out, err = self.main('--check', self.token)
        execve.assert_not_called()
        chdir.assert_not_called()
        self.assertEqual((code, err), (0, ''))
        summary = json.loads(out)
        self.assertEqual(summary, {'ok': True, 'mode': 'handoff', 'binary': 'codex', 'cwd': str(self.work),
                                   'envKeys': sorted(saved['env']), 'connectionMode': 'attach', 'prepared': True,
                                   'agent': 'codex', 'profile': 'codex:.codex', 'sourceEnvironment': 'default',
                                   'firstInput': 'app-server'})
        self.assertIn('CODEX_HOME', summary['envKeys'])
        for value in (saved['env']['PATH'], saved['env']['HOME'] + '"', NATIVE_ID, 'unix://', 'fixture.sock'):
            self.assertNotIn(value, out)
        self.assertTrue((self.folder / 'launch.json').exists())
        self.assertFalse((self.folder / 'started.json').exists())

    def test_dry_run_check_validates_a_request_and_keeps_nothing(self):
        request = {'source': {**CLAUDE_SOURCE, 'cwd': str(self.private)},
                   'target': {'agent': 'codex', 'account': 'codex:.codex-private'}}
        before = sorted(str(p) for p in self.handoffs.rglob('*'))
        calls = list(self.native_calls)
        code, out, err = self.main('--check', '-', stdin=json.dumps(request))
        self.assertEqual((code, err), (0, ''))
        summary = json.loads(out)
        self.assertEqual((summary['prepared'], summary['binary'], summary['cwd']), (False, 'codex', str(self.private)))
        self.assertEqual(summary['sourceEnvironment'], 'private')
        self.assertIn('GIT_CONFIG_NOSYSTEM', summary['envKeys'])
        self.assertEqual((summary['firstInput'], summary['appServer']), ('app-server', 'running'))
        self.assertEqual(self.native_calls, calls)
        self.assertEqual(sorted(str(p) for p in self.handoffs.rglob('*')), before)
        # The host's own boundary verdict is reported as a refusal.
        request['target']['account'] = 'codex:.codex'
        code, out, err = self.main('--check', '-', stdin=json.dumps(request))
        self.assertEqual((code, out), (1, ''))
        self.assertIn('인계 점검에 실패했습니다. 원본과 대상의 실행 환경 경계가 다릅니다.', err)
        code, _, err = self.main('--check', '-', stdin='{not json')
        self.assertEqual(code, 1)
        self.assertIn('점검 요청 JSON', err)


class RuntimeBundleTest(RemoteHandoffHome):
    def test_runtime_bundle_carries_every_module_the_remote_handoff_imports(self):
        for name in ('transfer_worker.py', 'launch.py', 'managed_launch.py', 'transfer_native.py',
                     'native_chat.py', 'collector.py', 'settings.py', 'instance.py', 'agent_router.py'):
            self.assertIn(name, transfer.RUNTIME_MODULES)
        flow = Transfers([], self.home / 'board')
        data = base64.b64decode(flow.runtime()['runtime'])
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            self.assertIn(b'def stage_handoff', bundle.read('transfer_worker.py'))
        # Any change to the helper changes the SHA, so hosts reinstall it automatically.
        self.assertEqual(flow.runtime()['sha256'], hashlib.sha256(data).hexdigest())

    def test_installed_helper_runs_the_check_in_its_own_process(self):
        flow = Transfers([], self.home / 'board')
        helper = self.home / 'worker.pyz'
        helper.write_bytes(base64.b64decode(flow.runtime()['runtime']))
        request = {'source': {**CODEX_SOURCE, 'cwd': str(self.work)},
                   'target': {'agent': 'claude', 'account': 'claude:default'}}
        env = {'HOME': str(self.home), 'PATH': '/usr/bin:/bin', 'LANG': 'en_US.UTF-8'}
        result = subprocess.run([sys.executable, '-I', str(helper), 'handoff', '--check', '-'],
                                input=json.dumps(request).encode(), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        summary = json.loads(result.stdout)
        self.assertEqual((summary['binary'], summary['agent'], summary['firstInput'], summary['connectionMode']),
                         ('claude', 'claude', 'argument', 'direct'))
        self.assertNotIn('CODEX_HOME', summary['envKeys'])


HANDOFF_HOSTS = [{'name': 'board', 'label': '보드', 'local': True},
         {'name': 'air', 'label': '원격', 'local': False, 'ssh': 'air', 'python': '/usr/bin/python3'}]
HANDOFF_PROFILES = [
    {'id': 'claude:default', 'agent': 'claude', 'home': '.claude', 'label': 'Claude', 'available': True,
     'environment': 'default'},
    {'id': 'codex:.codex', 'agent': 'codex', 'home': '.codex', 'label': 'Codex', 'available': True,
     'environment': 'default'},
    {'id': 'codex:.codex-private', 'agent': 'codex', 'home': '.codex-private', 'label': 'Private Codex',
     'available': True, 'environment': 'private'},
    {'id': 'codex:.codex-off', 'agent': 'codex', 'home': '.codex-off', 'label': 'Off', 'available': False,
     'reason': '이 호스트에 저장된 로그인 파일이 없습니다.', 'environment': 'default'},
]


class HandoffTerminals:
    max_terminals = 4

    def __init__(self):
        self.records, self.created = [], []

    def list(self):
        return [dict(row) for row in self.records]

    @contextmanager
    def reserve(self, key):
        yield

    def create(self, key, argv, cwd, env, metadata):
        self.created.append((argv, cwd, metadata))
        record = {'id': str(len(self.records) + 1) * 32, 'key': key, 'alive': True, **metadata}
        self.records.append(record)
        return dict(record)


class WorkflowRemoteHandoffTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir='/tmp', prefix='sh-board-')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        config = self.home / '.config/sessionholic/config.json'
        config.parent.mkdir(parents=True, mode=0o700)
        config.write_text(json.dumps(HANDOFF_CONFIG))
        self.state = self.home / 'state'
        self.row = {**CLAUDE_SOURCE, 'cwd': '/Users/u/Work/project', 'title': '원격 작업', 'account': 'Claude'}
        self.reads = []

        def runner(host, args, timeout):
            if args[0] == 'snapshot':
                return {'claude': [self.row] if host['name'] == 'air' else [], 'codex': [], 'errors': []}
            self.reads.append((host['name'], args))
            return {'messages': HANDOFF_MESSAGES}
        self.board = server.Board(HANDOFF_HOSTS, 60, runner)
        for host in HANDOFF_HOSTS:
            self.board.poll(host)
        self.terms = HandoffTerminals()
        self.flow = server.Workflow(self.board, self.terms, self.state)
        self.flow.profiles = lambda: []
        self.profile_calls = []

        def profiles(host, refresh=False):
            self.profile_calls.append((host['name'], refresh))
            return HANDOFF_PROFILES
        self.flow.transfers.profiles = profiles
        self.rpcs = []
        self.reply = None

        def rpc(host, op, args=None, timeout=30):
            self.rpcs.append((host['name'], op, args, timeout))
            self.flow.transfers.runtime_paths[host['name']] = '/Users/u/.local/state/rt/worker-' + 'a' * 64 + '.pyz'
            if isinstance(self.reply, Exception):
                raise self.reply
            if self.reply is not None:
                return self.reply
            return {'token': transfer_worker.handoff_token(args['requestId']), 'cwd': args['source']['cwd'],
                    'connectionMode': 'attach', 'warnings': [],
                    'nativeSource': {'host': 'air', 'agent': 'codex', 'home': '.codex',
                                     'cwd': args['source']['cwd'], 'id': NATIVE_ID}}
        self.flow.transfers.rpc = rpc
        for patcher in (patch.dict(os.environ, {'HOME': str(self.home)}),
                        patch('server.shutil.which', side_effect=lambda name, **kw: '/usr/bin/' + name)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def plan(self, account='codex:.codex', agent='codex', host='air'):
        ref = {key: self.row[key] for key in ('agent', 'id', 'home')}
        ref['host'] = 'air'
        return self.flow.plan({'source': ref, 'target': {'host': host, 'agent': agent, 'account': account}})

    def test_another_agent_account_or_host_is_refused_without_contacting_it(self):
        for target in ({'account': 'codex:.codex', 'agent': 'codex'},
                       {'account': 'claude:default', 'agent': 'claude', 'host': 'board'}):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, server.ELSEWHERE_UNSUPPORTED):
                self.plan(**target)
        self.assertEqual((self.profile_calls, self.rpcs, self.reads, self.terms.created), ([], [], [], []))
        # The same account on the same remote host is still a plain attach.
        self.assertEqual(self.plan(agent='claude', account='claude:default')['mode'], 'attach')


if __name__=='__main__':unittest.main()
