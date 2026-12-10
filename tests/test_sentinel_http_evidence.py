"""A numeric digest or metric is not evidence of an HTTP500 response."""
import pytest

from engines.sentinel_autopilot_engine import classify_autopilot_issue


@pytest.mark.parametrize('evidence', [
    'snapshot_id:wrong!=abc500def1234abc',
    'matches_available:499!=500',
    'request_id=a500a',
    'HTTP 5000',
    'counter:1500',
])
def test_identifiers_and_counts_do_not_fabricate_http_failure(evidence):
    issue=classify_autopilot_issue({'category':'sports_data_contract',
        'title':'Metricas deportivas fuera de contrato','severity':'high','evidence':evidence})
    assert issue['severity']==issue['risk_level']=='high'
    assert issue['requires_approval'] is True and issue['safe_to_auto_fix'] is False


@pytest.mark.parametrize('evidence', ['HTTP 500','HTTP500','HTTP status: 500',
    'HTTP_status=500','Error 500','500 Internal Server Error','500 en ruta cliente'])
def test_explicit_server_error_remains_critical(evidence):
    issue=classify_autopilot_issue({'category':'performance','title':'Fallo de ruta',
        'severity':'low','evidence':evidence})
    assert issue['severity']==issue['risk_level']=='critical'
    assert issue['requires_approval'] is True and issue['safe_to_auto_fix'] is False


@pytest.mark.parametrize('evidence', ['secret visible','admin exposed',
    'cron without secret','traceback'])
def test_existing_security_signals_remain_critical(evidence):
    issue=classify_autopilot_issue({'category':'security','title':'Control propio',
        'severity':'low','evidence':evidence})
    assert issue['severity']=='critical'
    assert issue['requires_approval'] is True and issue['safe_to_auto_fix'] is False
