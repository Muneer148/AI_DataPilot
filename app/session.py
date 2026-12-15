"""Server-side dataset session management for AI_DataPilot.

WARNING: This in-memory session store is NOT suitable for production or
multi-process deployments. Use a persistent session store (e.g., Redis,
database-backed sessions) in production environments.

Session TTL: 30 minutes inactivity
Max sessions: 1000 (oldest cleaned when exceeded)
Thread-safe: Yes (uses threading.Lock)
Input binding: SHA-256 fingerprint of the raw input data
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional


# Configuration
SESSION_TTL_SECONDS = 30 * 60  # 30 minutes
MAX_SESSIONS = 1000


@dataclass
class Session:
    """Represents a dataset preparation session."""
    token: str
    input_fingerprint: str
    prepared_data: dict[str, Any] | None = None
    preparation_metadata: dict[str, Any] | None = None
    approved: bool = False
    created_at: float = field(default_factory=time.time)
    last_accessed_at: float = field(default_factory=time.time)


class SessionStore:
    """Thread-safe in-memory session store.
    
    NOT suitable for multi-process production deployments.
    """
    
    _instance: SessionStore | None = None
    _lock: threading.Lock
    _sessions: dict[str, Session]
    
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions = {}
    
    @classmethod
    def get_instance(cls) -> SessionStore:
        """Get the singleton session store instance."""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance
    
    def _compute_fingerprint(self, data: bytes | str) -> str:
        """Compute SHA-256 fingerprint of input data.

        Args:
            data: Raw CSV text or bytes (for binary files like XLSX)

        Returns:
            Hexadecimal SHA-256 fingerprint
        """
        if isinstance(data, str):
            return hashlib.sha256(data.encode('utf-8')).hexdigest()
        else:
            return hashlib.sha256(data).hexdigest()

    def create(self, input_data: bytes | str) -> tuple[str, str]:
        """Create a new session.

        Args:
            input_data: Raw CSV text or bytes used for fingerprinting

        Returns:
            Tuple of (session_token, input_fingerprint)
        """
        token = str(uuid.uuid4())
        fingerprint = self._compute_fingerprint(input_data)
        
        with self._lock:
            # Cleanup if at max capacity
            if len(self._sessions) >= MAX_SESSIONS:
                self._cleanup_oldest_locked()
            
            self._sessions[token] = Session(
                token=token,
                input_fingerprint=fingerprint,
                created_at=time.time(),
                last_accessed_at=time.time(),
            )
        
        return token, fingerprint
    
    def get(self, token: str, expected_fingerprint: Optional[str] = None) -> Optional[Session]:
        """Get session by token, optionally verifying fingerprint.
        
        Args:
            token: Session token
            expected_fingerprint: If provided, only return if fingerprint matches
            
        Returns:
            Session if found and valid, None otherwise
        """
        with self._lock:
            session = self._sessions.get(token)
            if session is None:
                return None
            
            # Check TTL
            now = time.time()
            if now - session.last_accessed_at > SESSION_TTL_SECONDS:
                del self._sessions[token]
                return None
            
            # Update last accessed time
            session.last_accessed_at = now
            
            # Verify fingerprint if provided
            if expected_fingerprint is not None:
                if session.input_fingerprint != expected_fingerprint:
                    # Don't delete session, just reject fingerprint mismatch
                    return None
            
            return session
    
    def store_prepared(self, token: str, prepared_data: dict[str, Any], 
                       metadata: dict[str, Any]) -> bool:
        """Store prepared dataset and metadata for a session.
        
        Args:
            token: Session token
            prepared_data: Serialized prepared dataset
            metadata: Preparation metadata
            
        Returns:
            True if stored, False if session not found
        """
        with self._lock:
            session = self._sessions.get(token)
            if session is None:
                return False
            
            # Verify TTL
            now = time.time()
            if now - session.last_accessed_at > SESSION_TTL_SECONDS:
                del self._sessions[token]
                return False
            
            session.prepared_data = prepared_data
            session.preparation_metadata = metadata
            session.last_accessed_at = now
            return True
    
    def approve(self, token: str, expected_fingerprint: str) -> bool:
        """Approve a preview session only for the exact dataset fingerprint."""
        with self._lock:
            session = self._sessions.get(token)
            if session is None:
                return False
            now = time.time()
            if now - session.last_accessed_at > SESSION_TTL_SECONDS:
                del self._sessions[token]
                return False
            if session.input_fingerprint != expected_fingerprint:
                return False
            session.approved = True
            session.last_accessed_at = now
            return True

    def delete(self, token: str) -> bool:
        """Delete a session.
        
        Args:
            token: Session token
            
        Returns:
            True if deleted, False if not found
        """
        with self._lock:
            if token in self._sessions:
                del self._sessions[token]
                return True
            return False
    
    def cleanup_expired(self) -> int:
        """Remove all expired sessions.
        
        Returns:
            Number of sessions removed
        """
        now = time.time()
        count = 0
        
        with self._lock:
            expired = [
                token for token, session in self._sessions.items()
                if now - session.last_accessed_at > SESSION_TTL_SECONDS
            ]
            for token in expired:
                del self._sessions[token]
                count += 1
        
        return count
    
    def _cleanup_oldest_locked(self) -> None:
        """Remove oldest session. Must be called with lock held."""
        if not self._sessions:
            return
        
        oldest_token = min(
            self._sessions,
            key=lambda t: self._sessions[t].last_accessed_at
        )
        del self._sessions[oldest_token]
    
    def count(self) -> int:
        """Return current session count."""
        with self._lock:
            return len(self._sessions)


# Module-level instance for convenience
_store: SessionStore | None = None


def _get_store() -> SessionStore:
    """Get or create the global session store."""
    global _store
    if _store is None:
        _store = SessionStore()
    return _store


def create_session(input_data: bytes | str) -> tuple[str, str]:
    """Create a new session.
    
    Args:
        input_data: Raw CSV text or bytes used for fingerprinting
        
    Returns:
        Tuple of (session_token, input_fingerprint)
    """
    return _get_store().create(input_data)


def get_session(token: str, input_fingerprint: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Get session data if valid.
    
    Args:
        token: Session token
        input_fingerprint: Expected fingerprint for validation
        
    Returns:
        Dict with 'prepared_data', 'preparation_metadata', 'input_fingerprint' or None
    """
    session = _get_store().get(token, input_fingerprint)
    if session is None:
        return None
    return {
        'prepared_data': session.prepared_data,
        'preparation_metadata': session.preparation_metadata,
        'input_fingerprint': session.input_fingerprint,
        'approved': session.approved,
    }


def approve_session(token: str, input_data: bytes | str) -> bool:
    """Approve a session only if the supplied content matches its preview."""
    fingerprint = _get_store()._compute_fingerprint(input_data)
    return _get_store().approve(token, fingerprint)


def store_prepared(token: str, prepared_data: dict[str, Any], 
                   metadata: dict[str, Any]) -> bool:
    """Store prepared dataset in session."""
    return _get_store().store_prepared(token, prepared_data, metadata)


def delete_session(token: str) -> bool:
    """Delete a session."""
    return _get_store().delete(token)


def cleanup_expired() -> int:
    """Remove expired sessions."""
    return _get_store().cleanup_expired()
