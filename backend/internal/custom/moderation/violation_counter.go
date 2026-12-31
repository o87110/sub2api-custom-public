package moderation

import (
	"context"
	"database/sql"
	"fmt"
	"time"
)

// ViolationCounter is the narrow custom read port used by the official moderation service.
type ViolationCounter interface {
	CountFlaggedByUserSince(ctx context.Context, userID int64, since time.Time, excludeCyberPolicy bool) (int, error)
	CountAPIAuditFlaggedByUserSince(ctx context.Context, userID int64, since time.Time, excludeCyberPolicy bool) (int, error)
}

type sqlViolationCounter struct {
	db *sql.DB
}

// NewViolationCounter creates the custom read-only violation counter.
func NewViolationCounter(db *sql.DB) ViolationCounter {
	return &sqlViolationCounter{db: db}
}

func (c *sqlViolationCounter) CountFlaggedByUserSince(
	ctx context.Context,
	userID int64,
	since time.Time,
	excludeCyberPolicy bool,
) (int, error) {
	if userID <= 0 {
		return 0, nil
	}
	if c == nil || c.db == nil {
		return 0, fmt.Errorf("custom violation counter database is unavailable")
	}

	// Evidence-only rows never count as penalties, not even after the user leaves
	// the risk-control allowlist. The mode literals must match
	// service.ContentModerationModeCyberLogOnly and ContentModerationModeRiskControlLogOnly;
	// 'image_safety' must match service.ContentModerationActionImageSafety.
	// Historical invalid_prompt rows may predate the log-only mode.
	var count int
	err := c.db.QueryRowContext(ctx, `
WITH last_auto_ban AS (
    SELECT MAX(created_at) AS at
    FROM content_moderation_logs
    WHERE user_id = $1 AND auto_banned = TRUE
)
SELECT COUNT(*)
FROM content_moderation_logs
WHERE user_id = $1
  AND flagged = TRUE
  AND action <> 'hash_block'
  AND action <> 'image_safety'
  AND action <> 'cyber_policy_out_of_scope'
  AND highest_category <> 'openai_safety:invalid_prompt'
  AND mode <> 'cyber_log_only'
  AND mode <> 'risk_control_log_only'
  AND ($3::bool IS FALSE OR action NOT IN ('cyber_policy', 'claude_safeguard', 'openai_safety'))
  AND created_at >= $2
  AND created_at > COALESCE((SELECT at FROM last_auto_ban), '-infinity'::timestamptz)
`, userID, since, excludeCyberPolicy).Scan(&count)
	if err != nil {
		return 0, fmt.Errorf("count custom content moderation violations: %w", err)
	}
	return count, nil
}

func (c *sqlViolationCounter) CountAPIAuditFlaggedByUserSince(
	ctx context.Context,
	userID int64,
	since time.Time,
	excludeCyberPolicy bool,
) (int, error) {
	if userID <= 0 {
		return 0, nil
	}
	if c == nil || c.db == nil {
		return 0, fmt.Errorf("custom violation counter database is unavailable")
	}

	// Same evidence-only rule as the default count: allowlist-period rows must not
	// become API-audit violations after the user leaves the allowlist.
	var count int
	err := c.db.QueryRowContext(ctx, `
WITH last_auto_ban AS (
    SELECT MAX(created_at) AS at
    FROM content_moderation_logs
    WHERE user_id = $1 AND auto_banned = TRUE
)
SELECT COUNT(*)
FROM content_moderation_logs
WHERE user_id = $1
  AND flagged = TRUE
  AND action IN ('allow', 'block', 'cyber_policy', 'claude_safeguard', 'openai_safety')
  AND highest_category <> 'openai_safety:invalid_prompt'
  AND mode <> 'cyber_log_only'
  AND mode <> 'risk_control_log_only'
  AND ($3::bool IS FALSE OR action IN ('allow', 'block'))
  AND created_at >= $2
  AND created_at > COALESCE((SELECT at FROM last_auto_ban), '-infinity'::timestamptz)
`, userID, since, excludeCyberPolicy).Scan(&count)
	if err != nil {
		return 0, fmt.Errorf("count custom API audit violations: %w", err)
	}
	return count, nil
}
