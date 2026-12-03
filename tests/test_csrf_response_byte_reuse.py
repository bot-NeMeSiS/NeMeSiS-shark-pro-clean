"""Byte/session/security contracts for the original CSRF hook; LOCAL SAFE only.

No provider, browser, production data or whole-page workload. One3.504MB owned
response is profiled per exact base/candidate run, outside body construction.
"""
from contextlib import contextmanager
import gc
import hashlib
import json
from pathlib import Path
import re
import sys
import tracemalloc

import pytest
from flask import session
from test_shark_selected_pick_boundary import shark_probe

TOKEN='owned-csrf-stable-token-not-a-real-secret'
HIDDEN='<input type="hidden" name="csrf_token" value="'+TOKEN+'">'
SECURITY={'X-Content-Type-Options':'nosniff','X-Frame-Options':'SAMEORIGIN',
          'Referrer-Policy':'strict-origin-when-cross-origin',
          'Permissions-Policy':'geolocation=(), microphone=(), camera=()',
          'X-Nemesis-Local-Safe':'1','X-Nemesis-Production':'disconnected'}


def app():
    a=sys.modules.get('app')
    assert a is not None and a.local_safe_mode_enabled()
    assert Path(a.__file__).resolve()==Path(__file__).resolve().parents[1]/'app.py'
    return a


def apply(body, *, token=TOKEN, content_type='text/html; charset=utf-8', chunks=False,
          streamed=False, direct=False):
    a=app()
    with a.app.test_request_context('/owned-csrf-hook',method='GET'):
        session.clear()
        if token is not None:session['csrf_token']=token
        value=(part for part in body) if streamed else body
        response=a.app.response_class(value,content_type=content_type,direct_passthrough=direct)
        response.headers['Content-Length']='7'
        response.headers['X-Owned-Header']='preserve'
        original=response.get_data() if not(streamed or direct or chunks) else None
        result=a.apply_security_headers_and_csrf(response)
        assert result is response
        state=dict(session)
        data=b''.join(result.response) if direct else result.get_data()
        headers=dict(result.headers)
        response.close()
        return data,headers,state,data is original


def headers_match(headers,body):
    assert headers['Content-Length']==str(len(body))
    assert headers['X-Owned-Header']=='preserve'
    assert all(headers.get(k)==v for k,v in SECURITY.items())


@pytest.mark.parametrize('body',[
    ('<form method="post">'+HIDDEN+'</form>').encode(),
    ('<!-- name="csrf_token" --><form method="post"></form><form method="POST"></form>').encode(),
    '<!doctype html><p>Partido original á 🦈</p>'.encode(),
    '<form method="get"><input name="q"></form>'.encode(),
])
def test_unchanged_utf8_preserves_exact_bytes_without_response_replacement(body):
    data,headers,state,same=apply(body)
    assert data==body and hashlib.sha256(data).digest()==hashlib.sha256(body).digest()
    headers_match(headers,body)
    assert state=={'csrf_token':TOKEN}
    # This is the intended red on base: old hook reencodes an unchanged payload.
    assert same is True


@pytest.mark.parametrize(('body','expected'),[
    ('<form method="post"></form>','<form method="post">'+HIDDEN+'</form>'),
    ('<FORM METHOD=POST action=/owned></FORM>','<FORM METHOD=POST action=/owned>'+HIDDEN+'</FORM>'),
    ("<form method='post'></form>","<form method='post'>"+HIDDEN+'</form>'),
    ('<form method="get"></form><form method="POST"></form>','<form method="get"></form><form method="POST">'+HIDDEN+'</form>'),
    ("<form method='post'><input name='csrf_token' value='owned-old'></form>",
     "<form method='post'>"+HIDDEN+"<input name='csrf_token' value='owned-old'></form>"),
])
def test_missing_marker_uses_the_unchanged_global_regex(body,expected):
    data,headers,state,_=apply(body.encode())
    assert data==expected.encode()
    headers_match(headers,data)
    assert state=={'csrf_token':TOKEN}


def test_new_session_still_gets_token_without_post_form():
    body=b'<p>No form</p>'
    data,headers,state,_=apply(body,token=None)
    assert data==body
    headers_match(headers,body)
    assert isinstance(state['csrf_token'],str) and len(state['csrf_token'])>=32
    assert b'csrf_token' not in data


@pytest.mark.parametrize('content_type',[
    'text/html; charset=iso-8859-1','text/html; charset=utf8','text/html',
])
def test_other_or_unspecified_charset_keeps_legacy_roundtrip(content_type):
    body=('<p>Already marked</p>'+HIDDEN).encode()
    data,headers,state,same=apply(body,content_type=content_type)
    assert data==body and same is False
    headers_match(headers,body)
    assert headers['Content-Type']==content_type and state=={'csrf_token':TOKEN}


def test_malformed_utf8_keeps_legacy_failure_and_does_not_issue_token():
    body=b'\xff<form method="post"></form>'
    data,headers,state,same=apply(body,token=None)
    assert data==body and same is True and state=={}
    assert headers['Content-Length']=='7'  # Existing broad exception path retained.
    assert all(headers.get(k)==v for k,v in SECURITY.items())


def test_streamed_html_keeps_legacy_consumption_and_token_injection():
    parts=[b'<form method="post">',b'</form>']
    data,headers,state,_=apply(parts,streamed=True)
    expected=('<form method="post">'+HIDDEN+'</form>').encode()
    assert data==expected and state=={'csrf_token':TOKEN}
    headers_match(headers,expected)


def test_chunk_sequence_keeps_legacy_flattening():
    parts=[b'<p>name="csrf_token"</p>',b'<form method="post"></form>']
    data,headers,state,_=apply(parts,chunks=True)
    assert data==b''.join(parts) and state=={'csrf_token':TOKEN}
    headers_match(headers,data)


def test_direct_passthrough_remains_outside_html_processing():
    parts=[b'<form method="post">',b'</form>']
    data,headers,state,_=apply(parts,streamed=True,direct=True,token=None)
    assert data==b''.join(parts) and state=={} and headers['Content-Length']=='7'
    assert all(headers.get(k)==v for k,v in SECURITY.items())


def test_nonhtml_response_does_not_gain_token_or_change_bytes():
    body=b'{"owned":true}'
    data,headers,state,same=apply(body,token=None,content_type='application/json')
    assert data==body and same is True and state=={} and headers['Content-Length']=='7'


@pytest.mark.parametrize('plan',['FREE','ELITE'])
def test_actual_server_form_rejects_bad_csrf_and_preserves_owned_role(shark_probe,plan):
    a=shark_probe['a']
    anonymous=a.app.test_client()
    form=anonymous.get('/cliente-login',base_url='http://127.0.0.1')
    html=form.get_data(as_text=True)
    assert form.status_code==200
    assert '<form' in html and re.search(r'method=["\']post["\']',html,re.I)
    token=re.search(r'name="csrf_token" value="([^"]+)"',html).group(1)
    with anonymous.session_transaction(base_url='http://127.0.0.1') as state:
        assert state['csrf_token']==token and not state.get('user_id')
    rejected=anonymous.post('/cliente-login',base_url='http://127.0.0.1',data={
        'login':shark_probe['users'][plan][1],'password':'not-used-by-CSRF',
        'csrf_token':'owned-wrong-token'})
    assert rejected.status_code==403
    with anonymous.session_transaction(base_url='http://127.0.0.1') as state:
        assert not state.get('user_id')
    # Original fixture logs in with real owned credentials/CSRF; no session role assigned.
    client,_=shark_probe['login'](plan)
    with client.session_transaction(base_url='http://127.0.0.1') as state:
        assert state['user_id']==shark_probe['users'][plan][0] and state['auth_session_id']
    forbidden=client.get('/api/admin/provider-health',base_url='http://127.0.0.1')
    assert forbidden.status_code==403
    with a.app.test_request_context('/owned-nojs'):
        assert a.get_user_membership(a.get_user_by_email(shark_probe['users'][plan][1]))==plan


def test_one_large_owned_response_records_hook_allocations(tmp_path):
    a=app();target=3504285
    prefix=b'<!doctype html><html lang="es"><body>'
    suffix=('<form method="post">'+HIDDEN+'</form></body></html>').encode()
    unit='<p>Partido original á 🦈. Sin datos productivos.</p>'.encode()
    count=(target-len(prefix)-len(suffix))//len(unit)
    body=prefix+unit*count+b' '*(target-len(prefix)-len(suffix)-len(unit)*count)+suffix
    assert len(body)==target
    with a.app.test_request_context('/owned-csrf-hook'):
        session['csrf_token']=TOKEN
        response=a.app.response_class(body,content_type='text/html; charset=utf-8')
        original_headers=dict(response.headers)
        gc.collect();tracemalloc.start(1)
        try:
            result=a.apply_security_headers_and_csrf(response)
            current,peak=tracemalloc.get_traced_memory()
            metadata=tracemalloc.get_tracemalloc_memory()
        finally:tracemalloc.stop()
        data=result.get_data()
        proof={'schema':'OWNED_CSRF_ROUNDTRIP_PROFILE_V1','synthetic_only':True,
               'base_commit':'3eeb05e2d5df44e3cbc3ca846200498123b39ddf',
               'input_bytes':len(body),'output_bytes':len(data),
               'input_sha256':hashlib.sha256(body).hexdigest(),
               'output_sha256':hashlib.sha256(data).hexdigest(),
               'reused_body_bytes':data is body,'python_current_after_hook':current,
               'python_peak_hook':peak,'tracer_internal_bytes':metadata,
               'response_headers':dict(result.headers),'input_headers':original_headers,
               'session_token_unchanged':session['csrf_token']==TOKEN,
               'hook_source_sha256':hashlib.sha256((Path(__file__).resolve().parents[1]/'app.py').read_bytes()).hexdigest(),
               'limits':['One owned response per base/candidate, no statistical or productive latency/RSS claim.',
                         'Body constructed before tracing; decodedHTML temporary remains legacy.',
                         'Header/session/body equivalence checked by contract cases and actual App authentication/CSRF control.']}
        (tmp_path/'csrf-hook-memory.json').write_text(json.dumps(proof,indent=2)+'\n',encoding='utf-8')
        assert data==body and proof['input_sha256']==proof['output_sha256']
        assert result.headers['Content-Length']==str(target) and proof['session_token_unchanged']
        response.close()
        assert proof['reused_body_bytes'] is True

def test_custom_response_subclass_keeps_legacy_set_data():
    a=app()
    class OwnedCustomResponse(a.app.response_class):
        def set_data(self,value):
            self.owned_set_count=getattr(self,'owned_set_count',0)+1
            return super().set_data(value)
    with a.app.test_request_context('/owned-csrf-hook'):
        session['csrf_token']=TOKEN
        body=('<p>name="csrf_token"</p>').encode()
        response=OwnedCustomResponse(body,content_type='text/html; charset=utf-8')
        response.owned_set_count=0
        result=a.apply_security_headers_and_csrf(response)
        assert result is response and result.get_data()==body
        assert response.owned_set_count==1 and result.get_data() is not body
        assert session['csrf_token']==TOKEN
        response.close()


def test_new_session_post_form_receives_its_own_generated_token():
    body=b'<form method="post"></form>'
    data,headers,state,_=apply(body,token=None)
    token=state['csrf_token']
    assert isinstance(token,str) and len(token)>=32
    expected=('<form method="post"><input type="hidden" name="csrf_token" value="'+token+'"></form>').encode()
    assert data==expected
    headers_match(headers,expected)
    assert app().validate_csrf(state,token) is True and app().validate_csrf(state,'owned-wrong') is False


def test_actual_missing_and_other_session_post_tokens_remain_rejected(shark_probe):
    a=shark_probe['a'];first=a.app.test_client();other=a.app.test_client()
    assert first.get('/cliente-login',base_url='http://127.0.0.1').status_code==200
    assert other.get('/cliente-login',base_url='http://127.0.0.1').status_code==200
    with other.session_transaction(base_url='http://127.0.0.1') as state:other_token=state['csrf_token']
    for payload in ({},{'csrf_token':other_token}):
        response=first.post('/cliente-login',base_url='http://127.0.0.1',data=payload)
        assert response.status_code==403
        with first.session_transaction(base_url='http://127.0.0.1') as state:
            assert not state.get('user_id')