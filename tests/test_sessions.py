"""Session lifecycle tests for AI_DataPilot.

Tests the session module's fingerprint-based caching, TTL expiry,
cleanup, thread safety, capacity limits, and prepared data storage.
"""
from __future__ import annotations

import threading
import time as time_module
from unittest.mock import patch

import pytest

import app.session as session_module
from app.session import (
    create_session,
    get_session,
    store_prepared,
    delete_session,
    cleanup_expired,
    SessionStore,
    SESSION_TTL_SECONDS,
)


def _reset_session_store():
    """Reset the module-level session store for test isolation."""
    session_module._store = SessionStore()


def test_create_session_unique_tokens():
    """Each create_session call returns a unique token and fingerprint."""
    _reset_session_store()
    
    token1, fp1 = create_session("month,year\n2026-01,Regular Rice\n2026-02,Regular Rice")
    token2, fp2 = create_session("month,year\n2026-01,Regular Rice\n2026-02,Regular Rice")

    assert token1 != token2, "Tokens must be unique"
    assert fp1 == fp2, "Identical input data must produce identical fingerprints"


def test_get_session_valid():
    """Valid session retrieval with token and fingerprint."""
    _reset_session_store()
    token, fingerprint = create_session("a,b,c\n1,2,3\n4,5,6")
    session = get_session(token, input_fingerprint=fingerprint)

    assert session is not None, "Session should be found"
    assert session["input_fingerprint"] == fingerprint, "Fingerprint should match"
    assert session["prepared_data"] is None, "prepared_data should be None initially"


def test_fingerprint_match_reuse():
    """Matching fingerprint enables prepared data reuse."""
    _reset_session_store()
    token, fingerprint = create_session("month,year\n2026-01,Regular Rice\n2026-02,Regular Rice")

    store_prepared(token, {"dataframe": "cached_df"}, {"rows": 2, "columns": 3})

    session_data = get_session(token, input_fingerprint=fingerprint)

    assert session_data is not None, "Session data should be retrievable"
    assert session_data["prepared_data"] is not None, "Prepared data should be stored"
    assert session_data["input_fingerprint"] == fingerprint


def test_fingerprint_mismatch_different_content():
    """Different content produces different fingerprints."""
    _reset_session_store()
    token, fp1 = create_session("a,b\n1,2\n3,4")
    _, fp2 = create_session("a,b\n5,6\n7,8")

    assert fp1 != fp2, "Different content must produce different fingerprints"

    session_data = get_session(token, input_fingerprint=fp2)
    assert session_data is None, "Wrong fingerprint should return None"


def test_ttl_expiration():
    """Test that sessions expire after TTL period using mock time."""
    _reset_session_store()
    FAKE_TIME = 100000.0  # Far in the future - past TTL
    
    with patch("app.session.time.time", return_value=FAKE_TIME):
        # Create session using module store
        store = session_module._store
        token, _ = store.create("a,b\n1,2")
        
        # Manually set timestamps to simulate old session
        store._sessions[token].created_at = 0.0
        store._sessions[token].last_accessed_at = 0.0
        
        # Verify session exists
        assert token in store._sessions, "Session should exist at creation time"
        
        count = cleanup_expired()
        
    assert count == 1, f"cleanup_expired should remove 1 session, got {count}"
    assert token not in store._sessions, "Session should be removed after TTL"


def test_cleanup_expired_removes_old_sessions():
    """cleanup_expired removes all expired sessions."""
    _reset_session_store()
    FAKE_TIME = 100000.0  # Far in the future - past TTL
    
    with patch("app.session.time.time", return_value=FAKE_TIME):
        # Create sessions using module store
        store = session_module._store
        for i in range(5):
            t, _ = store.create(f"a,b\n1,2{i}")
            store._sessions[t].last_accessed_at = 0.0
        
        # Verify sessions exist
        assert len(store._sessions) == 5
        
        count = cleanup_expired()
        
    assert count == 5, f"cleanup_expired should remove all 5 sessions, got {count}"


def test_thread_safety():
    """Concurrent access to session store does not corrupt state."""
    _reset_session_store()
    
    num_threads = 5
    sessions_per_thread = 10
    errors = []

    def create_many_sessions():
        try:
            for _ in range(sessions_per_thread):
                create_session(f"thread-data-{threading.current_thread().name}")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=create_many_sessions) for _ in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0, f"Thread errors: {errors}"


def test_max_capacity():
    """Session store caps at MAX_SESSIONS and cleans oldest when exceeded."""
    _reset_session_store()
    MAX_SESSIONS = 10

    with patch("app.session.MAX_SESSIONS", MAX_SESSIONS):
        store = session_module._store
        store._max_sessions = MAX_SESSIONS  # Patch instance attribute

        # Create sessions up to and beyond the limit
        for i in range(MAX_SESSIONS + 5):
            create_session(f"data-{i}")

        # Count sessions - should be at MAX_SESSIONS due to cleanup
        count = store.count()
        assert count <= MAX_SESSIONS, f"Count should be at most {MAX_SESSIONS}, got {count}"


def test_invalid_token_returns_none():
    """Invalid token returns None safely."""
    _reset_session_store()
    result = get_session("nonexistent-token-xyz")
    assert result is None, "Nonexistent token should return None"


def test_expired_token_returns_none():
    """Expired token returns None after TTL."""
    _reset_session_store()
    FAKE_TIME = 100000.0
    
    with patch("app.session.time.time", return_value=FAKE_TIME):
        # Create session using module store
        store = session_module._store
        token, fingerprint = store.create("a,b\n1,2")
        store._sessions[token].last_accessed_at = 0.0
        
        # Cleanup expired sessions
        cleanup_expired()

    # get_session should return None (session is gone)
    result = get_session(token, input_fingerprint=fingerprint)
    assert result is None, "Expired token should return None"


def test_prepared_data_storage_and_retrieval():
    """Prepared data can be stored and retrieved from a session."""
    _reset_session_store()
    csv_text = "month,year\n2026-01,Regular Rice\n2026-02,Regular Rice"
    token, fingerprint = create_session(csv_text)

    store_prepared(token, {"dataframe": "test_df"}, {"rows": 2, "columns": 2, "source": "test"})

    session_data = get_session(token, input_fingerprint=fingerprint)

    assert session_data is not None, "Session should be found"
    assert session_data["prepared_data"] is not None, "Prepared data should be stored"
    assert session_data["input_fingerprint"] == fingerprint
    assert session_data["preparation_metadata"]["rows"] == 2
