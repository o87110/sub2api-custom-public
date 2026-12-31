//go:build unit

package moderation

import (
	"context"
	"errors"
	"regexp"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/stretchr/testify/require"
)

func TestViolationCounterPermanentlyExcludesOutOfScopeAuditRows(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()

	counter := NewViolationCounter(db)
	since := time.Now().Add(-time.Hour)
	mock.ExpectQuery(regexp.QuoteMeta("AND action <> 'cyber_policy_out_of_scope'")).
		WithArgs(int64(1001), since, false).
		WillReturnRows(sqlmock.NewRows([]string{"count"}).AddRow(2))

	count, err := counter.CountFlaggedByUserSince(context.Background(), 1001, since, false)

	require.NoError(t, err)
	require.Equal(t, 2, count)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestViolationCounterExcludesImageSafetyEvidence(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()

	counter := NewViolationCounter(db)
	since := time.Now().Add(-time.Hour)
	mock.ExpectQuery(regexp.QuoteMeta("AND action <> 'hash_block'\n  AND action <> 'image_safety'\n  AND action <> 'cyber_policy_out_of_scope'")).
		WithArgs(int64(1001), since, false).
		WillReturnRows(sqlmock.NewRows([]string{"count"}).AddRow(0))

	count, err := counter.CountFlaggedByUserSince(context.Background(), 1001, since, false)

	require.NoError(t, err)
	require.Zero(t, count)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestViolationCounterExcludesInvalidPromptAndLogOnlyEvidence(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()

	counter := NewViolationCounter(db)
	since := time.Now().Add(-time.Hour)
	mock.ExpectQuery(regexp.QuoteMeta("AND action <> 'cyber_policy_out_of_scope'\n  AND highest_category <> 'openai_safety:invalid_prompt'\n  AND mode <> 'cyber_log_only'\n  AND mode <> 'risk_control_log_only'\n  AND ($3::bool IS FALSE OR action NOT IN ('cyber_policy', 'claude_safeguard', 'openai_safety'))")).
		WithArgs(int64(1001), since, false).
		WillReturnRows(sqlmock.NewRows([]string{"count"}).AddRow(0))

	count, err := counter.CountFlaggedByUserSince(context.Background(), 1001, since, false)

	require.NoError(t, err)
	require.Zero(t, count)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestViolationCounterAPIAuditCountExcludesInvalidPromptAndLogOnlyEvidence(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()

	counter := NewViolationCounter(db)
	since := time.Now().Add(-24 * time.Hour)
	mock.ExpectQuery(regexp.QuoteMeta("AND action IN ('allow', 'block', 'cyber_policy', 'claude_safeguard', 'openai_safety')\n  AND highest_category <> 'openai_safety:invalid_prompt'\n  AND mode <> 'cyber_log_only'\n  AND mode <> 'risk_control_log_only'")).
		WithArgs(int64(1001), since, false).
		WillReturnRows(sqlmock.NewRows([]string{"count"}).AddRow(0))

	count, err := counter.CountAPIAuditFlaggedByUserSince(context.Background(), 1001, since, false)

	require.NoError(t, err)
	require.Zero(t, count)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestViolationCounterPreservesCyberPolicyExclusionParameter(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()

	counter := NewViolationCounter(db)
	since := time.Now().Add(-time.Hour)
	mock.ExpectQuery(regexp.QuoteMeta("AND ($3::bool IS FALSE OR action NOT IN ('cyber_policy', 'claude_safeguard', 'openai_safety'))")).
		WithArgs(int64(1001), since, true).
		WillReturnRows(sqlmock.NewRows([]string{"count"}).AddRow(3))

	count, err := counter.CountFlaggedByUserSince(context.Background(), 1001, since, true)

	require.NoError(t, err)
	require.Equal(t, 3, count)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestViolationCounterPropagatesQueryFailure(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()

	counter := NewViolationCounter(db)
	mock.ExpectQuery("SELECT COUNT").
		WithArgs(int64(1001), sqlmock.AnyArg(), false).
		WillReturnError(errors.New("database unavailable"))

	_, err = counter.CountFlaggedByUserSince(context.Background(), 1001, time.Now(), false)

	require.ErrorContains(t, err, "count custom content moderation violations")
	require.ErrorContains(t, err, "database unavailable")
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestViolationCounterSkipsInvalidUser(t *testing.T) {
	counter := NewViolationCounter(nil)

	count, err := counter.CountFlaggedByUserSince(context.Background(), 0, time.Now(), false)

	require.NoError(t, err)
	require.Zero(t, count)
}

func TestViolationCounterCountsOnlyAPIAuditActions(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()

	counter := NewViolationCounter(db)
	since := time.Now().Add(-24 * time.Hour)
	mock.ExpectQuery(regexp.QuoteMeta("AND action IN ('allow', 'block', 'cyber_policy', 'claude_safeguard', 'openai_safety')")).
		WithArgs(int64(1001), since, false).
		WillReturnRows(sqlmock.NewRows([]string{"count"}).AddRow(4))

	count, err := counter.CountAPIAuditFlaggedByUserSince(context.Background(), 1001, since, false)

	require.NoError(t, err)
	require.Equal(t, 4, count)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestAPIAuditExcludesUpstreamRejectionsWhenConfigured(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()
	since := time.Now()
	mock.ExpectQuery(regexp.QuoteMeta("AND ($3::bool IS FALSE OR action IN ('allow', 'block'))")).
		WithArgs(int64(1001), since, true).
		WillReturnRows(sqlmock.NewRows([]string{"count"}).AddRow(1))

	count, err := NewViolationCounter(db).CountAPIAuditFlaggedByUserSince(context.Background(), 1001, since, true)
	require.NoError(t, err)
	require.Equal(t, 1, count)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestViolationCounterAPIAuditCountPropagatesQueryFailure(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer func() { _ = db.Close() }()

	counter := NewViolationCounter(db)
	mock.ExpectQuery("SELECT COUNT").
		WithArgs(int64(1001), sqlmock.AnyArg(), false).
		WillReturnError(errors.New("database unavailable"))

	_, err = counter.CountAPIAuditFlaggedByUserSince(context.Background(), 1001, time.Now(), false)

	require.ErrorContains(t, err, "count custom API audit violations")
	require.ErrorContains(t, err, "database unavailable")
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestViolationCounterAPIAuditCountSkipsInvalidUser(t *testing.T) {
	counter := NewViolationCounter(nil)

	count, err := counter.CountAPIAuditFlaggedByUserSince(context.Background(), 0, time.Now(), false)

	require.NoError(t, err)
	require.Zero(t, count)
}
