"""End-to-end consumer contracts against the selected Bridge listener."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import unittest

APP = Path(os.environ.get('CONTEXTRAIL_BRIDGE_APP', Path.home()/'.codex/services/engineering-memory/app'))
sys.path[:0] = [str(APP), str(APP.parent/'tests')]
from admission_fixture import admit_note
from memory_runtime import MemoryRuntime, markdown
from resource_broker import ResourceBroker
from resource_client import send, receive, MAX_REQUEST, MAX_RESPONSE
from tests import test_native_client_context as fixtures


class ResidentHooks(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.NativeContextTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        layout = f.cli('client-prepare', '--session', 'owner', '--epoch', 0, '--snapshot',
                       f.exported['snapshot'], '--output', f.root/'client layout')
        self.registry = Path(layout['registry'])
        self.home = f.root/'service'
        vault = self.home/'vault'
        vault.mkdir(parents=True)
        paths = {'registry': str(self.registry), 'workspace': str(f.workspace)}
        config = {'vault':str(vault), 'memory_models':False,
                  'native_bindings':{'primary':dict(paths, client='claude', rail_only=False),
                                     'separate':dict(paths, client='codex', rail_only=True)}}
        (self.home/'config.json').write_text(json.dumps(config), encoding='utf8')
        memory = MemoryRuntime(vault, self.home/'state.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(memory.close)
        for name, scope in [('orbit', f.workspace), ('foreign', f.root/'other')]:
            note = vault/(name+'.md')
            note.write_text(markdown(dict(title='ORBIT refund',scope=str(scope),permalink='main/'+name),
                'ORBIT refund requires exactly one business effect. '+name), encoding='utf8')
            admit_note(memory, note)
        memory.catalog_reconcile()
        self.broker = ResourceBroker(self.home,config)
        self.broker.attach_context(memory)
        self.addCleanup(self.broker.close)
        self.broker.start()
        self.payload = dict(cwd=str(f.workspace), session_id='resident-pair', prompt='ORBIT refund',
                            hook_event_name='UserPromptSubmit')

    def exchange(self, binding='primary', client='claude', rail_only=False, *, flush=True, change=None,
                 session=None, token=None, accepted=True, **extra):
        params = dict(binding=binding,client=client,rail_only=rail_only,payload={**self.payload,**extra})
        message = dict(method='engineering/native_hook',params=params)
        with socket.create_connection(self.broker.server.server_address, timeout=5) as sock:
            send(sock, dict(token=token or self.broker.token,message=message,session=session),MAX_REQUEST)
            answer = receive(sock,MAX_RESPONSE)
            if change:
                change()
            if flush and answer.get('ack'):
                send(sock,dict(flushed=True),MAX_REQUEST)
                self.assertIs(receive(sock,MAX_RESPONSE)['acknowledged'],accepted)
            return answer

    def text(self, **kwargs):
        answer = self.exchange(**kwargs)
        self.assertIn('output',answer)
        return answer['output'].get('hookSpecificOutput',{}).get('additionalContext','')

    def test_combined_retry_flush_and_generation(self):
        from contextrail import Store
        for flush in (False,True):
            item = json.loads(self.text(flush=flush, task_id='foreign', context_generation=[-1],transcript_path=None))
            self.assertEqual(item['task']['task_id'], self.f.scope.task)
            self.assertIn('one business effect', item['memory']['text'])
            self.assertNotIn('foreign', item['memory']['text'])
        self.assertFalse(self.text(task_id='new', context_generation=999))
        with Store(self.f.initial['store']) as store:
            with store.transaction():
                store._event(self.f.scope,'native_compact.returned',client='claude',
                             native_session=self.payload['session_id'],source_event='new-compact')
        self.assertIn('one business effect',json.loads(self.text())['memory']['text'])
        self.assertFalse(self.text())
        self.assertEqual(self.broker.stats()['starts'],0)

    def test_managed_release_routes_are_revocable_and_workspace_scoped(self):
        settings = {'native_bindings': self.broker.config.pop('native_bindings')}
        self.broker.config['knowledge_context'] = settings
        self.assertFalse(self.text(cwd=str(self.f.root/'other')))
        result = json.loads(self.text(change=settings['native_bindings'].clear, accepted=False))
        self.assertEqual(result['task']['task_id'], self.f.scope.task)
        self.assertIn('one business effect', result['memory']['text'])
        self.assertNotIn('foreign', result['memory']['text'])
        self.assertIn('broker_error', self.exchange())

    def test_independent_bridge_and_rail_no_double_injection(self):
        self.assertFalse(self.text(binding='', hook_event_name='SessionStart', source='startup'))
        self.assertIn('one business effect',self.text(binding=''))
        self.assertFalse(self.text(binding='', context_generation=123,_native_hook_client='codex'))
        self.assertFalse(self.text(binding='',hook_event_name='PreToolUse',tool_name='Read',
                                   tool_input={},_context_hint=['ORBIT refund','read']))
        self.assertFalse(self.text(binding='',hook_event_name='SessionStart',source='compact'))
        self.assertIn('one business effect', self.text(binding=''))
        rail = json.loads(self.text(binding='separate', client='codex', rail_only=True))
        self.assertEqual(rail['task']['task_id'],self.f.scope.task)
        self.assertFalse(rail['memory']['text'])

    def test_rejection_and_revocation(self):
        for kwargs in [dict(client='codex'),dict(rail_only=True),dict(binding=str(self.registry)),
                       dict(token='unknown'),dict(session={'session_id':'spoof'}),
                       dict(cwd=str(self.f.root/'other'))]:
            result=self.exchange(**kwargs)
            self.assertFalse(result.get('output',{}).get('hookSpecificOutput'),result)
            self.assertFalse(result.get('ack'))
        def toggle(enabled):
            from contextrail.native_clients import toggle_client
            toggle_client(self.registry,'claude',enabled)
        self.assertIn('one business effect',self.text(change=lambda:toggle(False),accepted=False))
        self.assertFalse(self.text())
        toggle(True)
        self.assertIn('one business effect',self.text())

    def test_same_session_id_on_another_client_is_a_separate_delivery(self):
        self.broker.config['native_bindings']['other-client'] = dict(
            self.broker.config['native_bindings']['primary'],client='codex')
        for name,client in [('primary','claude'),('other-client','codex')]:
            first = json.loads(self.text(binding=name,client=client))
            self.assertIn('one business effect', first['memory']['text'])
            self.assertEqual(self.text(binding=name,client=client),'')

    def test_changed_generation_does_not_confirm_optional_evidence(self):
        from contextrail import Store
        def compact():
            with Store(self.f.initial['store']) as store:
                with store.transaction():
                    store._event(self.f.scope,'native_compact.returned',client='claude',
                        native_session=self.payload['session_id'],source_event='during-output')
        self.assertIn('one business effect',self.text(change=compact,accepted=False))
        self.assertIn('one business effect',self.text())

    def test_authorized_but_unbound_session_only_gets_personal_memory(self):
        query = self.f.root/'query.json'
        query.write_text(json.dumps(dict(schema=1,workspace=str(self.f.workspace),task=self.f.scope.task,
            memory_home=str(self.home),native_sessions=[dict(client='claude',session='another')])),encoding='utf8')
        registry = json.loads(self.registry.read_bytes())
        for b in registry['bindings']:
            b.update(context_assistance=True,native_session_binding='current_files',query_binding=str(query))
        self.registry.write_text(json.dumps(registry),encoding='utf8')
        self.broker.config['native_bindings']['primary']['replaces_bridge'] = True
        text = self.text()
        self.assertIn('one business effect',text)
        self.assertNotIn(self.f.statement,text)
        self.assertNotIn('foreign',text)

    def test_joint_start_preserves_windows_inside_and_outside_approved_scope(self):
        route = self.broker.config['native_bindings']['primary']
        route.update(replaces_bridge=True, joint_start=True)
        query = self.f.root/'query.json'
        query.write_text(json.dumps(dict(schema=1, workspace=str(self.f.workspace),task=self.f.scope.task,
            memory_home=str(self.home), native_sessions=[dict(client='claude',session='another')])),encoding='utf8')
        registry = json.loads(self.registry.read_bytes())
        for b in registry['bindings']:
            b.update(context_assistance=True,native_session_binding='current_files',query_binding=str(query))
        self.registry.write_text(json.dumps(registry),encoding='utf8')
        for cwd,word in [(self.f.workspace,'one business effect'),(self.f.root/'other','foreign')]:
            fields = dict(cwd=str(cwd))
            def start(source,**extra):
                self.assertEqual(self.text(hook_event_name='SessionStart',source=source,**fields,**extra),'')
            start('startup')
            self.assertIn(word,self.text(**fields))
            start('resume')
            self.assertFalse(self.text(**fields))
            start('compact',agent_id='another')
            self.assertFalse(self.text(**fields))
            start('compact')
            self.assertIn(word,self.text(**fields))
            self.assertFalse(self.text(**fields))
            start('clear')
            self.assertIn(word,self.text(**fields))

    def test_detached_joint_start_reopens_personal_delivery_after_reconnect(self):
        from contextrail.resident import fallback
        registry = json.loads(self.registry.read_bytes())
        b, = [b for b in registry['bindings'] if b['client']=='claude']
        b['resident'] = dict(name='primary',home=str(self.home),rail_only=False)
        self.registry.write_text(json.dumps(registry),encoding='utf8')
        route = self.broker.config['native_bindings']['primary']
        route.update(replaces_bridge=True,joint_start=True,approved={k:v for k,v in b.items() if k!='enabled'})
        (self.home/'config.json').write_text(json.dumps(dict(knowledge_context=dict(
            native_bindings={'primary':route}))),encoding='utf8')
        other = dict(cwd=str(self.f.root/'other'))
        self.assertFalse(self.text(binding='',hook_event_name='SessionStart',source='startup',**other))
        self.assertIn('foreign',self.text(**other))
        self.assertFalse(self.text(**other))
        start = dict(self.payload,**other,hook_event_name='SessionStart',source='clear')
        self.assertEqual(fallback(self.registry,'claude',start,self.home,False),{})
        self.assertIn('foreign',self.text(**other))

    def test_concurrent_sessions_do_not_consume_each_others_results(self):
        from concurrent.futures import ThreadPoolExecutor
        sessions = ['independent-'+str(n) for n in range(4)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            for session, raw in zip(sessions,pool.map(lambda sid:self.text(session_id=sid),sessions)):
                context = json.loads(raw)
                self.assertEqual(context['origin']['native_session'],session)
                self.assertIn('one business effect',context['memory']['text'])
        for session in sessions:
            self.assertEqual(self.text(session_id=session),'')

    def test_installed_both_clients_upgrade_single_submit_remove_and_fallback(self):
        from contextrail.native_clients import install_clients,uninstall_clients,toggle_client
        from contextrail.client_config import USER_RECEIPT
        import shlex
        f = self.f
        users = f.root/'users'
        self.broker.config['native_user_root'] = str(users)
        binary = self.home/'app'/('native-hook.exe' if os.name=='nt' else 'native-hook')
        binary.parent.mkdir()
        inputs=['./native-hook/main.go']
        if (APP.parent/'native-hook/mcp.go').is_file():
            inputs.append('./native-hook/mcp.go')
        if (APP.parent/'native-hook/stdio.go').is_file():
            inputs.append('./native-hook/stdio.go')
        subprocess.run(['go','build','-trimpath','-o',binary,*inputs],
                       cwd=APP.parent,check=True,timeout=90)
        files = {'codex':users/'.codex/hooks.json','claude':users/'.claude/settings.json'}
        originals = {}
        for kind,path in files.items():
            path.parent.mkdir(parents=True)
            args = [binary.as_posix(),'--home',self.home.as_posix(),'--client',kind,'--',
                    Path(sys.executable).as_posix(),(self.home/'app/memory_cli.py').as_posix(),
                    'hook','--home',self.home.as_posix(),'--kind',kind]
            handler = {'type':'command','command':shlex.join(args),'timeout':30}
            if kind=='codex' and os.name=='nt':
                handler['commandWindows']="& "+" ".join("'"+s.replace("'","''")+"'" for s in args)
            other = lambda cmd:{'hooks':[{'type':'command','command':cmd}]}
            groups = [other('before'),{'hooks':[handler]},other('after')]
            originals[kind] = {'hooks':{'UserPromptSubmit':groups}}
            path.write_text(json.dumps(originals[kind]),encoding='utf8')
        def generate(name):
            return f.cli('client-prepare','--session','owner','--epoch',0,'--snapshot',f.exported['snapshot'],
                         '--output',f.root/name,'--resident-home',self.home)
        for name in ('first bound','second bound'):
            layout = generate(name)
            install_clients(f.root/name,f.workspace,user_home=users)
            self.assertFalse(install_clients(f.root/name,f.workspace,user_home=users)['applied'])
            for kind,path in files.items():
                groups = json.loads(path.read_bytes())['hooks']['UserPromptSubmit']
                self.assertEqual(len(groups),3)
                sys.path.insert(0,str(APP.parent))
                try:
                    from deployment import native_hooks
                    reapplied = native_hooks(json.loads(path.read_bytes()),Path(sys.executable),self.home,kind)
                finally:
                    sys.path.pop(0)
                self.assertEqual(reapplied['hooks']['UserPromptSubmit'],groups,
                                 'A Bridge upgrade must preserve a single submit command')
                self.assertEqual(groups[::2],originals[kind]['hooks']['UserPromptSubmit'][::2])
                command = shlex.split(groups[1]['hooks'][0]['command'])
                def invoke(**fields):
                    return json.loads(subprocess.run(command,check=True,capture_output=True,timeout=10,
                        input=json.dumps({**self.payload,'session_id':kind+name.split()[0],**fields}).encode()).stdout)
                item = json.loads(invoke()['hookSpecificOutput']['additionalContext'])
                self.assertEqual(item['task']['task_id'],f.scope.task)
                self.assertIn('one business effect',item['memory']['text'])
                self.assertEqual(invoke(),{})
                self.assertIn('foreign',invoke(cwd=str(f.root/'other'))['hookSpecificOutput']['additionalContext'])
                toggle_client(layout['registry'],kind,False)
                self.assertIn('one business effect',invoke(session_id='separate')['hookSpecificOutput']['additionalContext'])
                toggle_client(layout['registry'],kind,True)
        self.assertEqual(self.broker.stats()['starts'],0)
        self.broker.close()
        fallback = json.loads(invoke(session_id='no-server')['hookSpecificOutput']['additionalContext'])
        self.assertEqual(fallback['task']['task_id'],f.scope.task)
        uninstall_clients(f.workspace,user_home=users)
        self.assertFalse(json.loads((users/USER_RECEIPT).read_bytes())['clients'])
        for kind,path in files.items():
            self.assertEqual(json.loads(path.read_bytes()),originals[kind])
