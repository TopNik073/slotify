import json

import pytest

from starlette.requests import Request

from src.core.logger import mask_sensitive_data
from src.middlewares.logging_middleware import RequestLoggingMiddleware


@pytest.mark.parametrize(
    'field', ['password', 'newPassword', 'refreshToken', 'access_token', 'code', 'Authorization', 'idToken', 'state']
)
def test_secrets_are_masked_in_nested_json_with_trailing_newline(field):
    event = {'context': {'body': json.dumps({'nested': [{field: 'SENSITIVE', 'safe': 'visible'}]}) + '\n'}}
    result = mask_sensitive_data(None, 'info', event)
    assert 'SENSITIVE' not in json.dumps(result)
    assert 'visible' in json.dumps(result)


@pytest.mark.parametrize('body', [b'{"newPassword":"SENSITIVE"}\n', b'password=SENSITIVE', b'{broken:SENSITIVE'])
async def test_request_context_never_includes_raw_body_or_query_values(body):
    request = Request(
        {
            'type': 'http',
            'method': 'POST',
            'path': '/auth',
            'query_string': b'code=SENSITIVE&state=OTHER_SECRET',
            'headers': [],
            'client': ('127.0.0.1', 1234),
        }
    )
    request._body = body  # noqa: SLF001
    result = await RequestLoggingMiddleware.get_context(request)
    serialized = json.dumps(result)
    assert 'SENSITIVE' not in serialized
    assert 'OTHER_SECRET' not in serialized
    assert result['request']['query_fields'] == ['code', 'state']
