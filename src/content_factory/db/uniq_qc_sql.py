"""SQL statements of the uniq QC queue and its attempt records."""

from __future__ import annotations

_QC_COLUMNS = (
    "profile_id, source_path, copy_index, status, owner, lease_until, attempt, "
    "result_sha256, output_sha256, reason, checked_at, created_at, updated_at, "
    "content_id_status, content_id_reason, similarity_original, similarity_max_sibling, "
    "check_results, check_reason"
)

_PENDING = """
INSERT INTO uniq_qc (
    profile_id, source_path, copy_index, status, owner, lease_until, attempt,
    result_sha256, output_sha256, reason, checked_at, created_at, updated_at
) VALUES (?, ?, ?, 'pending', '', ?, 0, ?, ?, NULL, NULL, ?, ?)
ON CONFLICT(profile_id, source_path, copy_index) DO UPDATE SET
    status = 'pending',
    owner = '',
    lease_until = excluded.lease_until,
    attempt = 0,
    result_sha256 = excluded.result_sha256,
    output_sha256 = excluded.output_sha256,
    reason = NULL,
    checked_at = NULL,
    content_id_status = NULL,
    content_id_reason = NULL,
    similarity_original = NULL,
    similarity_max_sibling = NULL,
    check_results = NULL,
    check_reason = NULL,
    updated_at = excluded.updated_at
"""

_ENSURE_PENDING = """
INSERT INTO uniq_qc (
    profile_id, source_path, copy_index, status, owner, lease_until, attempt,
    result_sha256, output_sha256, reason, checked_at, created_at, updated_at
) VALUES (?, ?, ?, 'pending', '', ?, 0, ?, ?, NULL, NULL, ?, ?)
ON CONFLICT(profile_id, source_path, copy_index) DO NOTHING
"""

_DUE = """
SELECT q.*
FROM uniq_qc q
JOIN uniq_claims c
  ON c.profile_id = q.profile_id
 AND c.source_path = q.source_path
 AND c.copy_index = q.copy_index
WHERE c.status = 'completed'
  AND (
    q.status IN ('pending', 'retry')
    OR (q.status = 'running' AND q.lease_until < ?)
  )
{profiles}
ORDER BY q.updated_at, q.profile_id, q.source_path, q.copy_index
LIMIT ?
"""

_CLAIM = """
UPDATE uniq_qc
SET status = 'running', owner = ?, lease_until = ?,
    attempt = CASE WHEN attempt < 3 THEN attempt + 1 ELSE 3 END,
    reason = NULL, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND (
    status IN ('pending', 'retry')
    OR (status = 'running' AND lease_until < ?)
  )
"""

_PASS = """
UPDATE uniq_qc
SET status = 'passed', owner = ?, lease_until = ?, output_sha256 = ?,
    result_sha256 = ?, reason = NULL, checked_at = ?, updated_at = ?,
    content_id_status = ?, content_id_reason = ?, similarity_original = ?,
    similarity_max_sibling = ?, check_results = ?, check_reason = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = 'running' AND owner = ?
  AND (
      SELECT COUNT(*)
      FROM uniq_qc AS q
      JOIN uniq_claims AS c
        ON c.profile_id = q.profile_id
       AND c.source_path = q.source_path
       AND c.copy_index = q.copy_index
      WHERE c.profile_id = ?
        AND c.source_path = ?
        AND c.source_sha256 = ?
        AND q.status = 'passed'
        AND c.copy_index <> ?
  ) < 3
"""

_CHECKED_CLAIM = """
UPDATE uniq_claims
SET journaled = 1, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = ? AND run_id = ? AND item = ?
"""

_RETRY = """
UPDATE uniq_qc
SET status = 'retry', owner = ?, lease_until = ?, reason = ?, checked_at = ?,
    updated_at = ?, content_id_status = ?, content_id_reason = ?,
    similarity_original = ?, similarity_max_sibling = ?,
    check_results = ?, check_reason = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = 'running' AND owner = ?
"""

_FAIL = """
UPDATE uniq_qc
SET status = 'failed', owner = ?, lease_until = ?, reason = ?, checked_at = ?,
    updated_at = ?, content_id_status = ?, content_id_reason = ?,
    similarity_original = ?, similarity_max_sibling = ?,
    check_results = ?, check_reason = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = 'running' AND owner = ?
"""

_FAIL_CHECK = _FAIL

_FAIL_EXHAUSTED = """
UPDATE uniq_qc
SET status = 'failed', owner = '', lease_until = ?, reason = ?, checked_at = ?,
    updated_at = ?, check_reason = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status IN ('pending', 'running', 'retry')
"""

_INVALIDATE = """
UPDATE uniq_qc
SET status = 'retry', owner = '', lease_until = ?, reason = ?, checked_at = ?,
    updated_at = ?, content_id_status = NULL, content_id_reason = NULL,
    similarity_original = NULL, similarity_max_sibling = NULL,
    check_results = NULL, check_reason = NULL
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = 'passed'
"""

_RESET = """
DELETE FROM uniq_qc
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
"""

_CLEAR_ATTEMPTS = """
DELETE FROM uniq_attempts
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
"""

_CLAIM_COMPLETED = """
UPDATE uniq_claims
SET status = ?, error = ?, lease_until = ?, journaled = 0,
    published_path = NULL, published_result_path = NULL, output_sha256 = NULL,
    result_json = NULL, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = ?
  AND run_id = ? AND item = ?
"""

_CLAIM_CLOSED = """
UPDATE uniq_claims
SET status = ?, error = ?, lease_until = ?, journaled = 1, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = ?
  AND run_id = ? AND item = ?
"""

_READ = f"""
SELECT {_QC_COLUMNS} FROM uniq_qc
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
"""

_INSERT_ATTEMPT = """
INSERT INTO uniq_attempts (
    profile_id, source_path, copy_index, attempt, status, reason,
    similarity_original, similarity_max_sibling, check_results, check_reason, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(profile_id, source_path, copy_index, attempt) DO UPDATE SET
    status = excluded.status,
    reason = excluded.reason,
    similarity_original = excluded.similarity_original,
    similarity_max_sibling = excluded.similarity_max_sibling,
    check_results = excluded.check_results,
    check_reason = excluded.check_reason,
    created_at = excluded.created_at
"""

_FAILED_ATTEMPTS = """
SELECT COUNT(*) FROM uniq_attempts
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = 'failed'
"""

_PASSED_COUNT = """
SELECT COUNT(*) FROM uniq_qc q
JOIN uniq_claims c
  ON c.profile_id = q.profile_id
 AND c.source_path = q.source_path
 AND c.copy_index = q.copy_index
WHERE c.profile_id = ? AND c.source_path = ? AND c.source_sha256 = ?
  AND q.status = 'passed'
"""

_PASSED_COUNT_EXCLUDING = _PASSED_COUNT + "  AND c.copy_index <> ?\n"

_PASSED_SIBLINGS = """
SELECT c.published_path
FROM uniq_qc q
JOIN uniq_claims c
  ON c.profile_id = q.profile_id
 AND c.source_path = q.source_path
 AND c.copy_index = q.copy_index
WHERE c.profile_id = ? AND c.source_path = ? AND c.source_sha256 = ?
  AND q.status = 'passed' AND c.published_path IS NOT NULL
  AND c.copy_index <> ?
ORDER BY c.copy_index
"""

_LOCK_SOURCE_VERSION = """
SELECT 1 FROM uniq_claims
WHERE profile_id = ? AND source_path = ? AND source_sha256 = ?
ORDER BY copy_index
{lock}
"""
