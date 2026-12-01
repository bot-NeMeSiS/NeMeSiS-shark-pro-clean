"""Actual localhost browser responses through the existing exact-click producer."""
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from threading import Thread
import pytest
from tools.run_autonomous_product_qa import _exact_click


@pytest.fixture(scope='module')
def browser():
    playwright=pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as pw:
        executable=os.getenv('NEMESIS_QA_CHROMIUM') or pw.chromium.executable_path
        if not Path(executable).is_file():pytest.skip('QA Chromium is not installed; no installation or fallback')
        engine=pw.chromium.launch(headless=True,executable_path=executable,
            args=['--disable-background-networking'])
        try:yield engine
        finally:engine.close()


@pytest.mark.parametrize('status',[200,403,404,500])
@pytest.mark.parametrize('redirect',[False,True])
def test_exact_click_records_the_final_main_document_status(browser,status,redirect):
    target='/redirect' if redirect else '/target'
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path=='/redirect':
                self.send_response(302);self.send_header('Location','/target');self.end_headers();return
            code=200 if self.path=='/app' else status
            body=(f"<main><nav data-nav-zone='owned'><a href='{target}'>Owned route</a></nav></main>"
                if self.path=='/app' else '<main>Owned target document</main>').encode()
            self.send_response(code);self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    context=browser.new_context()
    context.route('**/*',lambda route:route.continue_() if route.request.url.startswith(base+'/') else route.abort())
    try:
        page=context.new_page();observed=[]
        page.on('response',lambda r:observed.append(r.status) if r.request.is_navigation_request() and r.request.frame==page.main_frame and r.url==base+'/target' else None)
        page.goto(base+'/app',wait_until='domcontentloaded')
        result=_exact_click(page,zone='owned',label='Owned route',expected_path='/target',
            screen='/app',viewport='desktop',screenshot='OWNED_NO_CAPTURE')
        assert observed==[status]
        assert result['http_status']==status
        assert result['actual_path']=='/target'
        assert result['clicked'] is True and result['hit_target'] is True and result['page_ready'] is True
    finally:
        context.close();server.shutdown();server.server_close();thread.join(timeout=2)
