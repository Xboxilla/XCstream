"""Lightweight restoration checks: AST execution only, no app import or I/O."""
import ast
import hashlib
import io
import json
from pathlib import Path
import threading
from types import SimpleNamespace as NS
import unittest

ROOT = Path(__file__).resolve().parents[1]
CURRENT = (ROOT/'xcstream_main.py').read_text()
# Exact original ast.dump comparisons, including docstrings (CPython 3.14).
PINS = json.loads((ROOT/'tests/oracles/original-ring-314.json').read_bytes())

def fingerprint(node):
    return hashlib.sha256(ast.dump(node).encode()).hexdigest()

def member(text, cls, name):
    return next(n for c in ast.parse(text).body if isinstance(c, ast.ClassDef) and c.name == cls
                for n in c.body if isinstance(n, ast.FunctionDef) and n.name == name)

def reader(text):
    return next(n for n in ast.walk(member(text, 'XCstreamProxyHandler', '_handle_stream'))
                if isinstance(n, ast.With) and any(isinstance(i.context_expr, ast.Call)
                and isinstance(i.context_expr.func, ast.Name) and i.context_expr.func.id == 'open'
                and isinstance(i.context_expr.args[0], ast.Name)
                and i.context_expr.args[0].id == 'reader_path' for i in n.items))

class OriginalRingRestorationTests(unittest.TestCase):
    def test_writer_and_stop_publication_exact_baseline(self):
        for name in ('_start_ts_public_writer', '_stop_ts_publication'):
            self.assertEqual(fingerprint(member(CURRENT, 'Engine', name)), PINS['writer'][name])

    def test_reader_exact_baseline_buffered_events(self):
        self.assertEqual(fingerprint(reader(CURRENT)), PINS['reader'])
        self.assertFalse(reader(CURRENT).items[0].context_expr.keywords)

    def test_no_experimental_runtime_activation_or_overrun(self):
        for text in ('RingPublication', 'RingReadError', 'ts_ring_publication',
                     'segmented_spool', 'spool_ram_bytes', 'storage_backend'):
            self.assertNotIn(text, CURRENT)

    def test_original_storage_defaults(self):
        def defaults(text):
            c=next(n for n in ast.parse(text).body if isinstance(n,ast.ClassDef) and n.name=='Config')
            return {n.target.id:ast.dump(n.value) for n in c.body if isinstance(n,ast.AnnAssign)
                    and n.target.id in ('max_buffer_bytes','use_ramdisk','buffer_dir')}
        self.assertEqual(defaults(CURRENT), PINS['defaults'])

    def test_handler_cleanup_passes_captured_identity(self):
        calls=[n for n in ast.walk(member(CURRENT,'XCstreamProxyHandler','_handle_stream'))
               if isinstance(n,ast.Call) and ast.unparse(n.func)=='Engine.stop_stream']
        self.assertEqual(len(calls),1)
        self.assertEqual({k.arg:ast.unparse(k.value) for k in calls[0].keywords},
                         {'expected_tuner':'t_sess','expected_session_gen':'delivery_session_gen'})

    def owned_stop(self,t):
        n=member(CURRENT,'Engine','stop_stream');n.decorator_list=[]
        g={'_state':NS(tuners={'T1':t}),'StreamState':NS(IDLE='IDLE')}
        exec(compile(ast.Module(body=[n],type_ignores=[]),'<isolated-owned-stop>','exec'),g)
        return g['stop_stream']

    def test_old_generation_cannot_stop_replacement(self):
        t=NS(lock=threading.RLock(),session_gen=4,status='STREAMING')
        self.owned_stop(t)('T1',expected_tuner=t,expected_session_gen=2)
        self.assertEqual((t.status,t.session_gen),('STREAMING',4))

    def test_replaced_tuner_object_cannot_be_stopped(self):
        t=NS(lock=threading.RLock(),session_gen=4,status='STREAMING')
        self.owned_stop(t)('T1',expected_tuner=object(),expected_session_gen=4)
        self.assertEqual(t.status,'STREAMING')

    def test_owned_and_unqualified_idle_stop_remain_valid(self):
        t=NS(lock=threading.RLock(),session_gen=4,status='IDLE',lifecycle='IDLE')
        stop=self.owned_stop(t)
        stop('T1',expected_tuner=t,expected_session_gen=4)
        stop('T1')
        self.assertEqual(t.session_gen,4)

    def test_actual_reader_sequential_bytes_and_cleanup(self):
        data=b'\x47'+bytes(187)
        stream=io.BytesIO(data*3);delivered=[]
        t=NS(status='STREAMING',writer_wrap_event=threading.Event(),writer_restart_event=threading.Event())
        def send(chunk):delivered.append(chunk);t.status='DEAD'
        opened=[]
        def open_fixture(*args,**kwargs):opened.append((args,kwargs));return stream
        g=dict(open=open_fixture,reader_path='fixture',_apply_nocache=lambda x:None,
               t_sess=t,self=NS(wfile=NS(write=send)))
        stream.fileno=lambda:0
        exec(compile(ast.Module(body=[reader(CURRENT)],type_ignores=[]),'<isolated-reader>','exec'),g)
        self.assertEqual(b''.join(delivered),data*3)
        self.assertTrue(stream.closed)
        self.assertEqual(opened,[(('fixture','rb'),{})])

if __name__=='__main__':unittest.main()
