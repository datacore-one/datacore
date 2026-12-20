"""Core credential transport and executor boundary regressions."""
import io
import urllib.error
import urllib.request
from unittest.mock import Mock
import pytest
import secret_http

def test_authenticated_redirect_cannot_reach_second_origin_or_reflect_secrets(monkeypatch):
    request = urllib.request.Request('https://api.example/key-SYNTHETIC', headers={'Authorization': 'Bearer SYNTHETIC'})
    def open_request(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 302, 'SYNTHETIC', {'Location':'https://other.test/SYNTHETIC'}, io.BytesIO(b'SYNTHETIC'))
    captured=[]
    monkeypatch.setattr(urllib.request, 'build_opener', lambda *handlers: captured.extend(handlers) or Mock(open=open_request))
    with pytest.raises(urllib.error.HTTPError) as caught:
        secret_http.urlopen(request)
    assert captured[0].redirect_request(request, None, 302, '', {}, 'https://other.test/') is None
    assert captured[1].proxies == {}
    assert caught.value.code == 302
    assert 'SYNTHETIC' not in str(caught.value) + caught.value.geturl() + str(caught.value.headers) + caught.value.read().decode()


def test_authenticated_response_bound_applies_across_reads():
    raw=io.BytesIO(b'12345')
    response=secret_http.BoundedResponse(raw); response.remaining=4
    assert response.read(2) == b'12'
    with pytest.raises(ValueError, match='size limit'):
        response.read()
    assert raw.closed


def test_actor_resolution_failure_is_an_executor_result(monkeypatch):
    import executors.base as base
    class NeverInvoked(base.Executor):
        name='test'
        def _invoke(self,*a): raise AssertionError('must not execute')
    monkeypatch.delenv('DATACORE_ACTOR',raising=False)
    monkeypatch.setattr(base,'_default_actor',lambda: (_ for _ in ()).throw(ValueError('identity missing')))
    result=NeverInvoked().run('task')
    assert 'identity missing' in result.error


@pytest.mark.parametrize('url',['http://example.test/api','http://localhost/api','http://127.0.0.2/api'])
def test_plaintext_api_opt_in_is_limited_to_explicit_loopback_literals(url):
    with pytest.raises(ValueError,match='HTTPS'):
        secret_http.urlopen(url,allow_loopback=True)


def test_malformed_authorization_header_does_not_leak_its_value():
    request=urllib.request.Request('https://example.invalid/',headers={'Authorization':'Bearer SYNTHETIC-PRIVATE\ninvalid'})
    with pytest.raises(ValueError) as caught:
        secret_http.urlopen(request,timeout=1)
    assert 'SYNTHETIC-PRIVATE' not in str(caught.value)
