# Brief: Audit Retry Logic in HTTP Client

## Goal
Identify why transient 502 responses are not retried in `src/http/client.py`, fix the bug with minimal changes, and add regression tests.

## Settled Facts (Do Not Re-Verify)
- Target repository: current working directory on branch `fix/http-retry`.
- Unit tests run with `pytest tests/test_http_client.py`.

## Scope & Constraints
- Only edit `src/http/client.py` and `tests/test_http_client.py`.
- Do not change the public function signatures or add new third-party dependencies.
- Do not commit or push.

## Steps & Acceptance Criteria
1. Reproduce the missing retry on HTTP 502 in a failing unit test.
2. Fix the status-code check and backoff behavior in `src/http/client.py` without adding speculative fallback paths.
3. Verify `pytest tests/test_http_client.py` passes cleanly.

## Deliverable
Return a concise final message (<= 8 lines) with:
- Root cause (`file:line`)
- Files changed
- Exact test command and pass/fail count
