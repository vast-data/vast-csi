"""
Comprehensive tests for concurrent token refresh behavior using condition variables.

These tests verify the thread-safe, single-authorization-at-a-time pattern
that prevents the "thundering herd" problem when multiple gRPC workers
attempt to refresh tokens simultaneously.
"""
import threading
import time
from unittest.mock import patch, MagicMock

import pytest

from vast_csi.session import get_vms_session, VmsSession
from vast_csi.configuration import Config
from vast_csi.exceptions import ApiError


@pytest.fixture(autouse=True)
def _reset_shared_vms_session(monkeypatch, mock_credentials):
    """Shared get_vms_session() cache: reset auth so tests don't leak tokens."""
    monkeypatch.setattr(Config, "vms_credentials_store", mock_credentials)
    get_vms_session.cache_clear()
    session = get_vms_session()
    session.headers["authorization"] = ""
    session._authorizing = False
    yield


def _session(auth=""):
    session = get_vms_session()
    session.headers["authorization"] = auth
    return session


class TestConcurrentTokenRefresh:
    """Tests for concurrent token refresh behavior using condition variables."""

    @patch("requests.Session.request")
    def test_concurrent_refresh_single_api_call(self, mock_request, monkeypatch, mock_credentials):
        """
        Test that multiple concurrent workers trigger only ONE token refresh API call.
        
        This is the primary test for the "thundering herd" prevention.
        """
        session = _session()
        
        # Track API call count
        api_call_count = [0]
        call_lock = threading.Lock()
        
        def mock_token_response(*args, **kwargs):
            with call_lock:
                api_call_count[0] += 1
            # Simulate network latency
            time.sleep(0.1)
            mock_response = MagicMock()
            mock_response.json.return_value = {"access": f"token-{api_call_count[0]}"}
            mock_response.raise_for_status = MagicMock()
            return mock_response
        
        mock_request.side_effect = mock_token_response
        
        # Simulate 10 concurrent workers all detecting 403 error
        num_workers = 10
        results = []
        threads = []
        
        def worker():
            session.refresh_auth_token()
            results.append(session.headers.get('authorization'))
        
        # Launch all workers simultaneously
        for _ in range(num_workers):
            t = threading.Thread(target=worker)
            threads.append(t)
            t.start()
        
        # Wait for all workers to complete
        for t in threads:
            t.join()
        
        # Assert: Only 1 API call should have been made
        assert mock_request.call_count == 1, f"Expected 1 API call, got {mock_request.call_count}"
        
        # Assert: All workers should have the same token
        assert len(set(results)) == 1, "All workers should have the same token"
        assert results[0] == "Bearer token-1"

    @patch("requests.Session.request")
    def test_concurrent_refresh_with_failure_retry(self, mock_request, monkeypatch, mock_credentials):
        """
        Test that if first worker fails, the next worker automatically retries.
        
        This tests the token clearing strategy.
        """
        session = _session()
        
        call_count = [0]
        call_lock = threading.Lock()
        
        def mock_token_response(*args, **kwargs):
            with call_lock:
                call_count[0] += 1
                current_call = call_count[0]
            
            time.sleep(0.05)  # Simulate latency
            
            if current_call == 1:
                # First call fails
                raise ConnectionError("Network timeout")
            else:
                # Second call succeeds
                mock_response = MagicMock()
                mock_response.json.return_value = {"access": "token-success"}
                mock_response.raise_for_status = MagicMock()
                return mock_response
        
        mock_request.side_effect = mock_token_response
        
        # Launch 5 concurrent workers
        num_workers = 5
        results = {"success": [], "failed": []}
        threads = []
        
        def worker():
            try:
                session.refresh_auth_token()
                results["success"].append(session.headers.get('authorization'))
            except (ApiError, ConnectionError):
                results["failed"].append(True)
        
        for _ in range(num_workers):
            t = threading.Thread(target=worker)
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        # Assert: Exactly 2 API calls (1 failed, 1 succeeded)
        assert mock_request.call_count == 2, f"Expected 2 API calls, got {mock_request.call_count}"
        
        # Assert: At least some workers succeeded with the retry
        assert len(results["success"]) > 0, "At least some workers should have succeeded"
        assert all(token == "Bearer token-success" for token in results["success"])

    @patch("requests.Session.request")
    def test_sequential_refresh_calls(self, mock_request, monkeypatch, mock_credentials):
        """
        Test that sequential (non-concurrent) refresh calls each trigger a new API call.
        
        This ensures the condition variable doesn't prevent legitimate sequential refreshes.
        """
        session = _session()
        
        call_count = [0]
        
        def mock_token_response(*args, **kwargs):
            call_count[0] += 1
            mock_response = MagicMock()
            mock_response.json.return_value = {"access": f"token-{call_count[0]}"}
            mock_response.raise_for_status = MagicMock()
            return mock_response
        
        mock_request.side_effect = mock_token_response
        
        # Pass observed header as stale so each call invalidates the current token
        session.refresh_auth_token()
        assert session.headers.get('authorization') == "Bearer token-1"
        
        session.refresh_auth_token(stale=session.headers.get("authorization"))
        assert session.headers.get('authorization') == "Bearer token-2"
        
        session.refresh_auth_token(stale=session.headers.get("authorization"))
        assert session.headers.get('authorization') == "Bearer token-3"
        
        # Assert: 3 API calls for 3 sequential refreshes
        assert mock_request.call_count == 3

    @patch("requests.Session.request")
    def test_waiting_workers_use_successful_token(self, mock_request, monkeypatch, mock_credentials):
        """
        Test that workers waiting on condition variable use the token from successful worker.
        """
        session = _session()
        
        # Slow token endpoint to ensure workers pile up
        def mock_token_response(*args, **kwargs):
            time.sleep(0.2)
            mock_response = MagicMock()
            mock_response.json.return_value = {"access": "shared-token"}
            mock_response.raise_for_status = MagicMock()
            return mock_response
        
        mock_request.side_effect = mock_token_response
        
        results = []
        threads = []
        start_barrier = threading.Barrier(10)  # Ensure all threads start together
        
        def worker():
            start_barrier.wait()  # Wait for all threads to be ready
            session.refresh_auth_token()
            results.append(session.headers.get('authorization'))
        
        for _ in range(10):
            t = threading.Thread(target=worker)
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        # Assert: All workers got the same token
        assert len(set(results)) == 1
        assert results[0] == "Bearer shared-token"
        
        # Assert: Only 1 API call despite 10 workers
        assert mock_request.call_count == 1

    @patch("requests.Session.request")
    def test_token_clearing_on_failure(self, mock_request, monkeypatch, mock_credentials):
        """
        Test that token is cleared before refresh attempt, preventing stale token bugs.
        """
        session = _session("Bearer old-token")
        
        def mock_token_failure(*args, **kwargs):
            raise ConnectionError("Network error")
        
        mock_request.side_effect = mock_token_failure
        
        try:
            session.refresh_auth_token(stale="Bearer old-token")
        except (ApiError, ConnectionError):
            pass
        
        # Assert: Token should be cleared (empty string, not old token)
        assert session.headers.get('authorization') == ''

    @patch("requests.Session.request")
    def test_concurrent_refresh_with_multiple_failures(self, mock_request, monkeypatch, mock_credentials):
        """
        Test multiple workers retrying after repeated failures.
        """
        session = _session()
        
        call_count = [0]
        call_lock = threading.Lock()
        
        def mock_token_response(*args, **kwargs):
            with call_lock:
                call_count[0] += 1
                current_call = call_count[0]
            
            time.sleep(0.05)
            
            if current_call <= 2:
                # First 2 calls fail
                raise ConnectionError(f"Network timeout {current_call}")
            else:
                # Third call succeeds
                mock_response = MagicMock()
                mock_response.json.return_value = {"access": "final-token"}
                mock_response.raise_for_status = MagicMock()
                return mock_response
        
        mock_request.side_effect = mock_token_response
        
        results = {"success": [], "failed": []}
        threads = []
        
        def worker():
            try:
                session.refresh_auth_token()
                results["success"].append(session.headers.get('authorization'))
            except (ApiError, ConnectionError):
                results["failed"].append(True)
        
        # Launch workers in waves to trigger multiple retries
        for _ in range(3):
            t = threading.Thread(target=worker)
            threads.append(t)
            t.start()
            time.sleep(0.01)  # Slight delay between workers
        
        for t in threads:
            t.join()
        
        # Assert: Exactly 3 attempts (2 failed, 1 succeeded)
        assert mock_request.call_count == 3
        
        # Assert: At least one worker succeeded
        assert len(results["success"]) > 0
        assert results["success"][0] == "Bearer final-token"

    def test_condition_variable_initialization(self, monkeypatch, mock_credentials):
        """
        Test that condition variable is properly initialized with the lock.
        """
        session = _session()
        
        # Assert: Condition variable should be initialized
        assert hasattr(session, '_token_refresh_cond')
        assert isinstance(session._token_refresh_cond, threading.Condition)
        
        # Assert: Authorizing flag should be initialized
        assert hasattr(session, '_authorizing')
        assert session._authorizing == False

    @patch("requests.Session.request")
    def test_no_race_condition_on_authorization_flag(self, mock_request, monkeypatch, mock_credentials):
        """
        Test that the _authorizing flag is properly protected and no race conditions occur.
        """
        session = _session()
        
        observed_authorizing_states = []
        state_lock = threading.Lock()
        
        def mock_token_response(*args, **kwargs):
            # Capture the state during refresh
            with state_lock:
                observed_authorizing_states.append(session._authorizing)
            time.sleep(0.1)
            mock_response = MagicMock()
            mock_response.json.return_value = {"access": "test-token"}
            mock_response.raise_for_status = MagicMock()
            return mock_response
        
        mock_request.side_effect = mock_token_response
        
        threads = []
        for _ in range(5):
            t = threading.Thread(target=session.refresh_auth_token)
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        # Assert: Only 1 API call
        assert mock_request.call_count == 1
        
        # Assert: _authorizing should be False after completion
        assert session._authorizing == False

    @patch("requests.Session.request")
    def test_finally_block_clears_authorizing_flag(self, mock_request, monkeypatch, mock_credentials):
        """
        Test that the finally block always clears _authorizing flag, even on exceptions.
        """
        session = _session()
        
        def mock_token_exception(*args, **kwargs):
            raise ConnectionError("Network error")
        
        mock_request.side_effect = mock_token_exception
        
        # Attempt refresh (will fail)
        try:
            session.refresh_auth_token()
        except (ApiError, ConnectionError):
            pass
        
        # Assert: _authorizing flag should be cleared despite exception
        assert session._authorizing == False

    @patch("requests.Session.request")
    def test_concurrent_workers_different_sessions(self, mock_request, monkeypatch, mock_credentials):
        """
        Test that different session instances don't interfere with each other.
        """
        # Create two separate sessions
        session1 = VmsSession.create(
            config=Config(), username="user1", password="pass1", token=None,
            tenant=None, endpoint="test.com", ssl_cert=None, cluster_name=None
        )
        session2 = VmsSession.create(
            config=Config(), username="user2", password="pass2", token=None,
            tenant=None, endpoint="test2.com", ssl_cert=None, cluster_name=None
        )
        
        call_count = [0]
        call_lock = threading.Lock()
        
        def mock_token_response(*args, **kwargs):
            with call_lock:
                call_count[0] += 1
                current_count = call_count[0]
            time.sleep(0.05)
            mock_response = MagicMock()
            mock_response.json.return_value = {"access": f"token-{current_count}"}
            mock_response.raise_for_status = MagicMock()
            return mock_response
        
        mock_request.side_effect = mock_token_response
        
        threads = []
        
        # 5 workers for session1
        for _ in range(5):
            t = threading.Thread(target=session1.refresh_auth_token)
            threads.append(t)
            t.start()
        
        # 5 workers for session2
        for _ in range(5):
            t = threading.Thread(target=session2.refresh_auth_token)
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        # Assert: 2 API calls (1 per session)
        assert mock_request.call_count == 2
        
        # Assert: Each session has its own token
        assert session1.headers.get('authorization') != session2.headers.get('authorization')

    @patch("requests.Session.request")
    def test_extreme_concurrency_500_threads(self, mock_request, monkeypatch, mock_credentials):
        """
        Stress test: 500 threads sharing one session, all triggering token refresh.
        Verify that only ONE token refresh HTTP call is made despite 500 concurrent workers.
        """
        session = _session()

        # Track how many times the actual token refresh HTTP call is made
        token_call_count = [0]
        token_call_lock = threading.Lock()

        def mock_token_and_api_request(*args, **kwargs):
            """Mock both token refresh and actual API calls"""
            url = args[1] if len(args) > 1 else kwargs.get('url', '')

            # Check if this is a token refresh call
            if '/v1/token/' in url:
                with token_call_lock:
                    token_call_count[0] += 1
                    call_number = token_call_count[0]

                # Simulate network latency to increase contention
                time.sleep(0.1)

                mock_response = MagicMock()
                mock_response.json.return_value = {"access": f"token-{call_number}"}
                mock_response.raise_for_status = MagicMock()
                mock_response.status_code = 200
                return mock_response

            # Otherwise it's an actual API call (like GET /views)
            mock_response = MagicMock()
            mock_response.status_code = 200
            # views.one() expects a list response
            mock_response.json.return_value = [
                {"id": 1, "name": "test-view", "path": "/test", "tenant_id": 1}
            ]
            return mock_response

        mock_request.side_effect = mock_token_and_api_request

        num_threads = 500
        threads = []
        results = {"success": 0, "failed": 0}
        results_lock = threading.Lock()
        start_barrier = threading.Barrier(num_threads)

        def worker():
            """Each worker makes an API request which will trigger token refresh"""
            try:
                start_barrier.wait(timeout=30)
                # GET triggers opportunistic refresh when authorization is empty
                session.views.one(name="test-view")
                with results_lock:
                    results["success"] += 1
            except Exception as e:
                with results_lock:
                    results["failed"] += 1
                print(f"Worker failed: {e}")

        for i in range(num_threads):
            t = threading.Thread(target=worker, name=f"worker-{i}")
            threads.append(t)
            t.start()

        for t in threads:
            t.join(timeout=30)

        # Critical assertion: Only ONE token refresh should have occurred
        assert token_call_count[0] == 1, f"Expected exactly 1 token refresh call, got {token_call_count[0]}"

        # All workers should have succeeded
        assert results["success"] == num_threads, f"Expected {num_threads} successes, got {results['success']}"
        assert results["failed"] == 0, f"Expected 0 failures, got {results['failed']}"

        # Verify the session has a valid token
        assert session.headers.get('authorization') == "Bearer token-1"

    @patch("requests.Session.request")
    def test_stale_header_still_refreshes(self, mock_request, monkeypatch, mock_credentials):
        """403-style: present bearer that matches stale must still hit /v1/token/."""
        session = _session("Bearer stale-token")

        mock_response = MagicMock()
        mock_response.json.return_value = {"access": "fresh-token"}
        mock_response.raise_for_status = MagicMock()
        mock_request.return_value = mock_response

        session.refresh_auth_token(stale="Bearer stale-token")

        assert mock_request.call_count == 1
        assert session.headers.get("authorization") == "Bearer fresh-token"

    @patch("requests.Session.request")
    def test_403_reuses_peer_token_when_header_updated_during_flight(
        self, mock_request, monkeypatch, mock_credentials
    ):
        """Late 403 after peer refresh must not re-refresh.

        Capturing stale *after* 403 reads the peer's new header, so
        stale==current and reuse never triggers. Snapshot auth *before* send.
        """
        session = _session("Bearer expired-token")
        token_calls = [0]
        get_calls = [0]

        def mock_token_and_api(*args, **kwargs):
            url = args[1] if len(args) > 1 else kwargs.get("url", "")
            if "/v1/token/" in str(url):
                token_calls[0] += 1
                mock_response = MagicMock()
                mock_response.json.return_value = {"access": "should-not-need-this"}
                mock_response.raise_for_status = MagicMock()
                mock_response.status_code = 200
                return mock_response

            get_calls[0] += 1
            mock_response = MagicMock()
            if get_calls[0] == 1:
                # Peer refreshed while our request (sent with expired) was in flight
                session.headers["authorization"] = "Bearer peer-fresh"
                mock_response.status_code = 403
                mock_response.content = b""
                return mock_response
            mock_response.status_code = 200
            mock_response.content = b'{"ok": true}'
            mock_response.json.return_value = {"ok": True}
            mock_response.raise_for_status = MagicMock()
            return mock_response

        mock_request.side_effect = mock_token_and_api
        with patch.object(session, "plugins", MagicMock()):
            session.request("GET", "views")

        assert token_calls[0] == 0, f"must reuse peer token, got {token_calls[0]} refreshes"
        assert session.headers.get("authorization") == "Bearer peer-fresh"

    @patch("requests.Session.request")
    def test_concurrent_stale_refresh_single_api_call(self, mock_request, monkeypatch, mock_credentials):
        """Concurrent 403-style refresh with the same observed stale → one HTTP call."""
        stale = "Bearer stale-token"
        session = _session(stale)

        def mock_token_response(*args, **kwargs):
            time.sleep(0.1)
            mock_response = MagicMock()
            mock_response.json.return_value = {"access": "fresh-token"}
            mock_response.raise_for_status = MagicMock()
            return mock_response

        mock_request.side_effect = mock_token_response

        num_workers = 500
        start_barrier = threading.Barrier(num_workers)
        threads = []

        def worker():
            start_barrier.wait(timeout=30)
            session.refresh_auth_token(stale=stale)

        for _ in range(num_workers):
            t = threading.Thread(target=worker)
            threads.append(t)
            t.start()
        for t in threads:
            t.join(timeout=60)

        assert mock_request.call_count == 1
        assert session.headers.get("authorization") == "Bearer fresh-token"

    @patch("requests.Session.request")
    def test_waiter_takes_over_after_failed_stale_refresh(self, mock_request, monkeypatch, mock_credentials):
        """After leader fails (header left ""), waiter with same stale must refresh — not reuse empty."""
        stale = "Bearer stale-token"
        session = _session(stale)

        call_count = [0]
        call_lock = threading.Lock()
        first_entered = threading.Event()
        release_first = threading.Event()

        def mock_token_response(*args, **kwargs):
            with call_lock:
                call_count[0] += 1
                n = call_count[0]
            if n == 1:
                first_entered.set()
                release_first.wait(timeout=5)
                raise ConnectionError("Network timeout")
            mock_response = MagicMock()
            mock_response.json.return_value = {"access": "recovered-token"}
            mock_response.raise_for_status = MagicMock()
            return mock_response

        mock_request.side_effect = mock_token_response

        results = {"ok": [], "err": []}

        def leader():
            try:
                session.refresh_auth_token(stale=stale)
                results["ok"].append("leader")
            except (ApiError, ConnectionError):
                results["err"].append("leader")

        def waiter():
            try:
                session.refresh_auth_token(stale=stale)
                results["ok"].append(session.headers.get("authorization"))
            except (ApiError, ConnectionError):
                results["err"].append("waiter")

        t_leader = threading.Thread(target=leader)
        t_waiter = threading.Thread(target=waiter)
        t_leader.start()
        assert first_entered.wait(timeout=5)
        t_waiter.start()
        # Let waiter block on _authorizing before leader fails
        time.sleep(0.05)
        release_first.set()
        t_leader.join(timeout=10)
        t_waiter.join(timeout=10)

        assert call_count[0] == 2, f"expected leader fail + waiter retry, got {call_count[0]}"
        assert "leader" in results["err"]
        assert results["ok"] == ["Bearer recovered-token"]
        assert session.headers.get("authorization") == "Bearer recovered-token"

    @patch("requests.Session.request")
    def test_concurrent_403_expiry_via_request_single_refresh(self, mock_request):
        """Expired-token herd through request(): many 403s → exactly one /v1/token/.

        Covers Volodymyr's scenario end-to-end (not direct refresh_auth_token(stale=...)).
        """
        expired = "Bearer expired-token"
        session = _session(expired)
        token_calls = [0]
        token_lock = threading.Lock()
        results = {"ok": 0, "err": 0}
        results_lock = threading.Lock()
        num_workers = 500
        start_barrier = threading.Barrier(num_workers)

        def mock_token_and_api(*args, **kwargs):
            url = args[1] if len(args) > 1 else kwargs.get("url", "")
            if "/v1/token/" in str(url):
                with token_lock:
                    token_calls[0] += 1
                time.sleep(0.05)
                mock_response = MagicMock()
                mock_response.json.return_value = {"access": "fresh-after-expiry"}
                mock_response.raise_for_status = MagicMock()
                mock_response.status_code = 200
                return mock_response

            mock_response = MagicMock()
            # 403 until a successful refresh installs the fresh bearer (incl. mid-refresh "")
            if session.headers.get("authorization") != "Bearer fresh-after-expiry":
                mock_response.status_code = 403
                mock_response.content = b""
                return mock_response
            mock_response.status_code = 200
            mock_response.content = b'[{"id": 1, "name": "test-view", "path": "/test", "tenant_id": 1}]'
            mock_response.json.return_value = [
                {"id": 1, "name": "test-view", "path": "/test", "tenant_id": 1}
            ]
            mock_response.raise_for_status = MagicMock()
            return mock_response

        mock_request.side_effect = mock_token_and_api

        def worker():
            try:
                start_barrier.wait(timeout=30)
                session.views.one(name="test-view")
                with results_lock:
                    results["ok"] += 1
            except Exception:
                with results_lock:
                    results["err"] += 1

        with patch.object(session, "plugins", MagicMock()):
            threads = [threading.Thread(target=worker) for _ in range(num_workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60)

        assert token_calls[0] == 1, f"expected 1 token refresh, got {token_calls[0]}"
        assert results["ok"] == num_workers, results
        assert results["err"] == 0, results
        assert session.headers.get("authorization") == "Bearer fresh-after-expiry"
