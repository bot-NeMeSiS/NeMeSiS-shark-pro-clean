"""Only legacy one-chunk Response buffer ownership; no providers or roles mocked."""
import sys
from flask import session


def test_plain_utf8_one_chunk_response_keeps_legacy_input_list_detachment():
    a=sys.modules["app"]
    assert a.local_safe_mode_enabled()
    original=b"<p>Owned stable UTF8 content</p>"
    producer_chunks=[original]
    with a.app.test_request_context("/owned-csrf-buffer",method="GET"):
        session["csrf_token"]="owned-fixed-token"
        response=a.Response(producer_chunks,content_type="text/html; charset=utf-8")
        assert type(response) is a.Response and response.response is producer_chunks
        assert response.is_streamed is False and response.direct_passthrough is False
        result=a.apply_security_headers_and_csrf(response)
        try:
            assert result.get_data()==original
            assert session["csrf_token"]=="owned-fixed-token"
            # Standard Response accepts an iterable owned by the producer. Base
            # set_data detached that iterable before WSGI consumes this response.
            producer_chunks[0]=b'<form method="post"><button>Other producer content</button></form>'
            assert result.headers["Content-Length"]==str(len(result.get_data()))
            assert result.get_data()==original
        finally:
            response.close()
