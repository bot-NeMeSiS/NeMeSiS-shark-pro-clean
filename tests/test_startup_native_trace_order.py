"""Exercise the actual native-test recorder, not App or a replica of its logic."""
import ast
import builtins
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import json
import threading
from types import SimpleNamespace

from test_startup_request_admission_native import CHILD


def test_native_recorder_cannot_append_an_old_snapshot_after_a_new_response(tmp_path):
    trace=tmp_path/'owned-trace.jsonl'
    before_first_open=threading.Event()
    second_started=threading.Event()
    release=threading.Event()
    state={'handler_calls':1}
    real_open=builtins.open

    def controlled_open(*args,**kwargs):
        if threading.current_thread().name.endswith('_0'):
            # The actual record() has already snapshotted state at this point.
            before_first_open.set()
            assert release.wait(5),'owned trace release missing'
        return real_open(*args,**kwargs)

    tree=ast.parse(CHILD)
    function=next(node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name=='record')
    namespace={'state':state,'connections':[],'json':json,'open':controlled_open,
        'record_lock':threading.Lock(),
        'os':SimpleNamespace(environ={'QA_TRACE':str(trace)}),
        'real':SimpleNamespace(APP_INITIALIZED=True,_SEEDED_DB_PATH='own',DB_PATH='own',_SEEDING_DB_PATH=None)}
    exec(compile(ast.Module(body=[function],type_ignores=[]),'actual-native-record','exec'),namespace)
    with ThreadPoolExecutor(max_workers=2,thread_name_prefix='trace') as pool:
        first=pool.submit(namespace['record'],'FIRST')
        try:
            assert before_first_open.wait(5)
            state['handler_calls']=2
            def second():
                second_started.set()
                namespace['record']('SECOND')
            other=pool.submit(second)
            assert second_started.wait(5)
            try:
                other.result(timeout=.1)
                overtook=True
            except FutureTimeout:
                overtook=False
        finally:
            release.set()
        first.result(timeout=5);other.result(timeout=5)
    rows=[json.loads(line) for line in trace.read_text().splitlines()]
    assert rows[-1]['handler_calls']==2,rows
    assert overtook is False,'a later response bypassed the complete record critical section'
