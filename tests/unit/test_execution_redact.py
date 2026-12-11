from vqa.execution.redact import redact_request, redact_response_body, redact_response_headers


def test_default_sensitive_headers_redacted_case_insensitively():
    request = {"path": {}, "query": {}, "headers": {"Authorization": "Bearer abc", "X-Other": "keep"}, "body": None}
    out = redact_request(request, sensitive_fields=[])
    assert out["headers"]["Authorization"] == "***REDACTED***"
    assert out["headers"]["X-Other"] == "keep"


def test_project_declared_sensitive_header_is_redacted():
    request = {"path": {}, "query": {}, "headers": {"X-ScendQR-API-Key": "secret123"}, "body": None}
    out = redact_request(request, sensitive_fields=["X-ScendQR-API-Key"])
    assert out["headers"]["X-ScendQR-API-Key"] == "***REDACTED***"


def test_body_fields_named_token_or_api_key_are_redacted_recursively():
    request = {
        "path": {},
        "query": {},
        "headers": {},
        "body": {"nested": {"api_key": "abc", "token": "xyz", "keep_me": "yes"}},
    }
    out = redact_request(request, sensitive_fields=[])
    assert out["body"]["nested"]["api_key"] == "***REDACTED***"
    assert out["body"]["nested"]["token"] == "***REDACTED***"
    assert out["body"]["nested"]["keep_me"] == "yes"


def test_redaction_does_not_mutate_the_original_request():
    request = {"path": {}, "query": {}, "headers": {"Authorization": "secret"}, "body": None}
    redact_request(request, sensitive_fields=[])
    assert request["headers"]["Authorization"] == "secret"


def test_response_body_and_headers_redaction():
    body = {"password": "hunter2", "id": "w_1"}
    assert redact_response_body(body, [])["password"] == "***REDACTED***"
    headers = {"Authorization": "abc"}
    assert redact_response_headers(headers, [])["Authorization"] == "***REDACTED***"


def test_redaction_applies_inside_lists():
    request = {
        "path": {},
        "query": {},
        "headers": {},
        "body": {"items": [{"token": "a"}, {"token": "b"}]},
    }
    out = redact_request(request, sensitive_fields=[])
    assert all(item["token"] == "***REDACTED***" for item in out["body"]["items"])


def test_cookie_headers_and_oauth_token_fields_are_redacted_by_default():
    headers = redact_response_headers({"Set-Cookie": "sid=abc", "Cookie": "sid=abc", "X-Other": "keep"}, [])
    assert headers == {"Set-Cookie": "***REDACTED***", "Cookie": "***REDACTED***", "X-Other": "keep"}
    body = redact_response_body({"access_token": "a", "refresh_token": "b", "client_secret": "c", "id": 1}, [])
    assert body == {"access_token": "***REDACTED***", "refresh_token": "***REDACTED***",
                    "client_secret": "***REDACTED***", "id": 1}


def test_scrub_text_removes_values_found_under_sensitive_names():
    from vqa.execution.redact import collect_secret_values, scrub_text

    secrets = collect_secret_values(
        ["X-Org-Key"], headers={"Authorization": "Bearer abcd1234", "X-Org-Key": "orgsecret"},
        body={"items": [{"token": "tok-9999"}], "name": "visible"},
    )
    text = "got 'tok-9999' with abcd1234 and orgsecret but name visible"
    assert scrub_text(text, secrets) == "got '***REDACTED***' with ***REDACTED*** and ***REDACTED*** but name visible"
