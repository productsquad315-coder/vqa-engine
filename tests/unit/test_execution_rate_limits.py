from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, ResponseSpec
from vqa.execution.runner import run_test
from vqa.execution.transport import Response

class Transport:
    def __init__(self, responses): self.responses=iter(responses)
    def send(self,*args,**kwargs): return next(self.responses)

def test_rate_limit_requires_retry_guidance_then_accepts_recovery():
    op=Operation("search","GET","/search",responses={"200":ResponseSpec("200"),"429":ResponseSpec("429")})
    test={"test_id":"search.rate_limit","operation_id":"search","rule":"G17","request":{},"metadata":{"kind":"rate_limit","rate_limit":{"operation":"search","retry_attempts":1,"retry_statuses":[200]}}}
    result=run_test(test,ContractModel("",(op,)),ResourcesConfig(),QAData(),Transport([Response(429,{"Retry-After":"0"},{},1),Response(200,{}, {},1)]),"run",[])
    assert result.status == "Pass"
    assert result.expected_status == 429


def test_rate_limit_default_still_fails_on_a_non_429_probe():
    # No expected_status configured -- the default (429) is unchanged, so a
    # probe that returns something else (e.g. 403) is still a Fail, same as
    # before expected_status existed.
    op=Operation("search","GET","/search",responses={"200":ResponseSpec("200"),"403":ResponseSpec("403")})
    test={"test_id":"search.rate_limit","operation_id":"search","rule":"G17","request":{},"metadata":{"kind":"rate_limit","rate_limit":{"operation":"search","retry_attempts":1,"retry_statuses":[200]}}}
    result=run_test(test,ContractModel("",(op,)),ResourcesConfig(),QAData(),Transport([Response(403,{"Retry-After":"0"},{},1)]),"run",[])
    assert result.status == "Fail"
    assert result.expected_status == 429
    assert "expected 429" in result.error


def test_rate_limit_with_declared_expected_status_detects_and_retries_against_it():
    # GitHub-style API: anonymous rate limiting signalled via 403, not 429.
    # A declared expected_status: 403 must be targeted instead of the
    # hardcoded 429 literal.
    op=Operation("search","GET","/search",responses={"200":ResponseSpec("200"),"403":ResponseSpec("403")})
    test={
        "test_id": "search.rate_limit",
        "operation_id": "search",
        "rule": "G17",
        "request": {},
        "metadata": {
            "kind": "rate_limit",
            "rate_limit": {
                "operation": "search",
                "expected_status": 403,
                "retry_attempts": 1,
                "retry_statuses": [200],
            },
        },
    }
    result = run_test(
        test, ContractModel("", (op,)), ResourcesConfig(), QAData(),
        Transport([Response(403, {"Retry-After": "0"}, {}, 1), Response(200, {}, {}, 1)]), "run", [],
    )
    assert result.status == "Pass"
    assert result.expected_status == 403


def test_rate_limit_with_declared_expected_status_fails_on_the_old_429():
    # Once expected_status: 403 is declared, a plain 429 probe no longer
    # satisfies the check -- it is targeted at the configured status only.
    op=Operation("search","GET","/search",responses={"200":ResponseSpec("200"),"429":ResponseSpec("429")})
    test={
        "test_id": "search.rate_limit",
        "operation_id": "search",
        "rule": "G17",
        "request": {},
        "metadata": {
            "kind": "rate_limit",
            "rate_limit": {
                "operation": "search",
                "expected_status": 403,
                "retry_attempts": 1,
                "retry_statuses": [200],
            },
        },
    }
    result = run_test(
        test, ContractModel("", (op,)), ResourcesConfig(), QAData(),
        Transport([Response(429, {"Retry-After": "0"}, {}, 1)]), "run", [],
    )
    assert result.status == "Fail"
    assert result.expected_status == 403
    assert "expected 403" in result.error
