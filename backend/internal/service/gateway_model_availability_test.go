//go:build unit

package service

import (
	"context"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestDiagnoseModelAvailabilityForPlatform_NoModel_AlwaysAvailable(t *testing.T) {
	repo := &mockAccountRepoForPlatform{accounts: nil, accountsByID: map[int64]*Account{}}
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), nil, "", PlatformOpenAI)

	require.True(t, diag.HasAccountsInPool, "empty model must return HasAccountsInPool=true so caller stays on 503")
	require.True(t, diag.HasModelSupport, "empty model must return HasModelSupport=true so caller stays on 503")
}

func TestDiagnoseModelAvailabilityForPlatform_EmptyPlatform_AlwaysAvailable(t *testing.T) {
	repo := &mockAccountRepoForPlatform{accounts: nil, accountsByID: map[int64]*Account{}}
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), nil, "gpt-5", "")

	require.True(t, diag.HasAccountsInPool)
	require.True(t, diag.HasModelSupport, "empty platform must fall back to {true,true} so caller stays on 503")
}

func TestDiagnoseModelAvailabilityForPlatform_NilReceiver(t *testing.T) {
	var svc *GatewayService

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), nil, "gpt-5", PlatformOpenAI)

	require.True(t, diag.HasAccountsInPool)
	require.True(t, diag.HasModelSupport)
}

func TestDiagnoseModelAvailabilityForPlatform_NoAccountsInPool(t *testing.T) {
	repo := &mockAccountRepoForPlatform{accounts: nil, accountsByID: map[int64]*Account{}}
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), nil, "gpt-5", PlatformOpenAI)

	require.False(t, diag.HasAccountsInPool)
	require.False(t, diag.HasModelSupport, "no accounts means no support; caller stays on 503 (empty-pool branch)")
}

func TestDiagnoseModelAvailabilityForPlatform_ExplicitMappingMatches(t *testing.T) {
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID:          1,
				Platform:    PlatformOpenAI,
				Status:      StatusActive,
				Schedulable: true,
				Credentials: map[string]any{
					"model_mapping": map[string]any{"gpt-5.1-codex-mini": "gpt-5.1-codex-mini"},
				},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	for i := range repo.accounts {
		repo.accountsByID[repo.accounts[i].ID] = &repo.accounts[i]
	}
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), nil, "gpt-5.1-codex-mini", PlatformOpenAI)

	require.True(t, diag.HasAccountsInPool)
	require.True(t, diag.HasModelSupport)
}

func TestDiagnoseModelAvailabilityForPlatform_EmptyMappingAllowsAll(t *testing.T) {
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{ID: 1, Platform: PlatformOpenAI, Status: StatusActive, Schedulable: true /* no ModelMapping = allow all */},
		},
		accountsByID: map[int64]*Account{},
	}
	for i := range repo.accounts {
		repo.accountsByID[repo.accounts[i].ID] = &repo.accounts[i]
	}
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), nil, "gpt-5.1-codex-mini", PlatformOpenAI)

	require.True(t, diag.HasModelSupport, "empty model_mapping must be treated as 'allow all' (Account.IsModelSupported semantics)")
}

func TestDiagnoseModelAvailabilityForPlatform_WildcardMappingMatches(t *testing.T) {
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID:          1,
				Platform:    PlatformOpenAI,
				Status:      StatusActive,
				Schedulable: true,
				Credentials: map[string]any{
					"model_mapping": map[string]any{"*": "gpt-5"},
				},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	for i := range repo.accounts {
		repo.accountsByID[repo.accounts[i].ID] = &repo.accounts[i]
	}
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), nil, "gpt-5.1-codex-mini", PlatformOpenAI)

	require.True(t, diag.HasModelSupport, "wildcard mapping must classify the request as 'serviceable'")
}

func TestDiagnoseModelAvailabilityForPlatform_NoMatchingModel_ReturnsNotFoundSignal(t *testing.T) {
	groupID := int64(42)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID:          1,
				Platform:    PlatformOpenAI,
				Status:      StatusActive,
				Schedulable: true,
				AccountGroups: []AccountGroup{
					{GroupID: groupID},
				},
				Credentials: map[string]any{"model_mapping": map[string]any{"gpt-5": "gpt-5"}},
			},
			{
				ID:          2,
				Platform:    PlatformOpenAI,
				Status:      StatusActive,
				Schedulable: true,
				AccountGroups: []AccountGroup{
					{GroupID: groupID},
				},
				Credentials: map[string]any{"model_mapping": map[string]any{"gpt-5-mini": "gpt-5-mini"}},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	for i := range repo.accounts {
		repo.accountsByID[repo.accounts[i].ID] = &repo.accounts[i]
	}
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), &groupID, "gpt-5.1-codex-mini", PlatformOpenAI)

	require.True(t, diag.HasAccountsInPool, "group has OpenAI accounts")
	require.False(t, diag.HasModelSupport, "no account mapping admits the requested model — handler should return 404")
}

func TestDiagnoseModelAvailabilityForPlatform_RateLimitedSupportingAccountRemainsConfigured(t *testing.T) {
	groupID := int64(42)
	cooldownUntil := time.Now().Add(time.Hour)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID:                     1,
				Platform:               PlatformAnthropic,
				Status:                 StatusActive,
				Schedulable:            true,
				RateLimitResetAt:       &cooldownUntil,
				OverloadUntil:          &cooldownUntil,
				TempUnschedulableUntil: &cooldownUntil,
				AccountGroups:          []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{
					"model_mapping": map[string]any{"claude-opus-4-8": "claude-opus-4-8"},
				},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	require.False(t, repo.accounts[0].IsSchedulable(), "test account must be excluded from normal scheduling while cooling down")
	svc := &GatewayService{
		accountRepo:       repo,
		cfg:               testConfig(),
		schedulerSnapshot: &SchedulerSnapshotService{}, // diagnosis must bypass the transient-only snapshot
	}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), &groupID, "claude-opus-4-8", PlatformAnthropic)

	require.True(t, diag.HasAccountsInPool)
	require.True(t, diag.HasModelSupport, "a configured model remains supported while every matching account is temporarily cooling down")
}

func TestOpenAIDiagnoseModelAvailabilityForPlatform_RateLimitedSupportingAccountRemainsConfigured(t *testing.T) {
	groupID := int64(43)
	cooldownUntil := time.Now().Add(time.Hour)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID:                     2,
				Platform:               PlatformOpenAI,
				Status:                 StatusActive,
				Schedulable:            true,
				RateLimitResetAt:       &cooldownUntil,
				OverloadUntil:          &cooldownUntil,
				TempUnschedulableUntil: &cooldownUntil,
				AccountGroups:          []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{
					"model_mapping": map[string]any{"claude-opus-4-8": "claude-opus-4-8"},
				},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	require.False(t, repo.accounts[0].IsSchedulable(), "test account must be excluded from normal scheduling while cooling down")
	svc := &OpenAIGatewayService{
		accountRepo:       repo,
		cfg:               testConfig(),
		schedulerSnapshot: &SchedulerSnapshotService{}, // diagnosis must bypass the transient-only snapshot
	}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), &groupID, "claude-opus-4-8", PlatformOpenAI)

	require.True(t, diag.HasAccountsInPool)
	require.True(t, diag.HasModelSupport, "OpenAI-compatible diagnosis must keep transiently limited supporting accounts in the configured pool")
}

func TestDiagnoseModelAvailabilityForPlatform_WrongPlatformFiltersOut(t *testing.T) {
	// Group has only Anthropic accounts; user routes to OpenAI gateway.
	// Diagnosis must NOT see Anthropic accounts (listSchedulableAccounts filters
	// by platform), so HasAccountsInPool is false and the caller stays on 503.
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID:          1,
				Platform:    PlatformAnthropic,
				Status:      StatusActive,
				Schedulable: true,
				Credentials: map[string]any{"model_mapping": map[string]any{"claude-sonnet-4-5": "claude-sonnet-4-5"}},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	for i := range repo.accounts {
		repo.accountsByID[repo.accounts[i].ID] = &repo.accounts[i]
	}
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), nil, "gpt-5", PlatformOpenAI)

	require.False(t, diag.HasAccountsInPool, "OpenAI route must not see Anthropic accounts in pool")
	require.False(t, diag.HasModelSupport)
}

func TestOpenAIDiagnoseModelAvailability_AllMappedPathsBlocked(t *testing.T) {
	groupID := int64(51)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID: 1, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
				AccountGroups: []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{"model_mapping": map[string]any{
					"public-model": "gpt-5.4-mini",
				}},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	ctx := WithCurrentGroupModelAccess(context.Background(), &Group{ModelsListConfig: GroupModelsListConfig{
		BlockedModels: []string{"gpt-5.4-mini"},
	}})
	svc := &OpenAIGatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(ctx, &groupID, "public-model", PlatformOpenAI)

	require.True(t, diag.HasAccountsInPool)
	require.False(t, diag.HasModelSupport)
	require.True(t, diag.PolicyBlocked, "all configured paths were removed by the local blocklist")
}

// 官方 v0.2.28 给无可用账号诊断加了按请求上下文键控的进程内缓存。二改的策略归因
// 取决于请求绑定的黑名单，不同策略下的诊断结果不得互相串用。
func TestModelAvailabilityDiagnosisCacheSeparatesGroupModelPolicies(t *testing.T) {
	groupID := int64(56)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{{
			ID: 1, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
			AccountGroups: []AccountGroup{{GroupID: groupID}},
			Credentials:   map[string]any{"model_mapping": map[string]any{"public-model": "gpt-5.4-mini"}},
		}},
		accountsByID: map[int64]*Account{},
	}
	blocked := WithCurrentGroupModelAccess(context.Background(), &Group{ModelsListConfig: GroupModelsListConfig{
		BlockedModels: []string{"gpt-5.4-mini"},
	}})
	unblocked := WithCurrentGroupModelAccess(context.Background(), &Group{})

	t.Run("openai", func(t *testing.T) {
		svc := &OpenAIGatewayService{accountRepo: repo, cfg: testConfig()}

		diag := svc.DiagnoseModelAvailabilityForPlatform(blocked, &groupID, "public-model", PlatformOpenAI)
		require.False(t, diag.HasModelSupport)
		require.True(t, diag.PolicyBlocked)

		diag = svc.DiagnoseModelAvailabilityForPlatform(unblocked, &groupID, "public-model", PlatformOpenAI)
		require.True(t, diag.HasModelSupport, "a diagnosis made under another policy must not be reused")
		require.False(t, diag.PolicyBlocked)
	})
	t.Run("gateway", func(t *testing.T) {
		svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

		diag := svc.DiagnoseModelAvailabilityForPlatform(blocked, &groupID, "public-model", PlatformOpenAI)
		require.False(t, diag.HasModelSupport)
		require.True(t, diag.PolicyBlocked)

		diag = svc.DiagnoseModelAvailabilityForPlatform(unblocked, &groupID, "public-model", PlatformOpenAI)
		require.True(t, diag.HasModelSupport, "a diagnosis made under another policy must not be reused")
		require.False(t, diag.PolicyBlocked)
	})
}

func TestOpenAIDiagnoseModelAvailability_ContinuesAfterBlockedMappedPath(t *testing.T) {
	groupID := int64(52)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID: 1, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
				AccountGroups: []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{"model_mapping": map[string]any{
					"public-model": "gpt-5.4-mini",
				}},
			},
			{
				ID: 2, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
				AccountGroups: []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{"model_mapping": map[string]any{
					"public-model": "gpt-5.6-sol",
				}},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	ctx := WithCurrentGroupModelAccess(context.Background(), &Group{ModelsListConfig: GroupModelsListConfig{
		BlockedModels: []string{"gpt-5.4-mini"},
	}})
	svc := &OpenAIGatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(ctx, &groupID, "public-model", PlatformOpenAI)

	require.True(t, diag.HasAccountsInPool)
	require.True(t, diag.HasModelSupport, "the allowed second path must remain schedulable")
	require.False(t, diag.PolicyBlocked)
}

func TestOpenAIDiagnoseModelAvailability_BlockedPathAfterAllowedPathKeepsSupport(t *testing.T) {
	groupID := int64(54)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID: 1, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
				AccountGroups: []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{"model_mapping": map[string]any{
					"public-model": "gpt-5.6-sol",
				}},
			},
			{
				ID: 2, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
				AccountGroups: []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{"model_mapping": map[string]any{
					"public-model": "gpt-5.4-mini",
				}},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	ctx := WithCurrentGroupModelAccess(context.Background(), &Group{ModelsListConfig: GroupModelsListConfig{
		BlockedModels: []string{"gpt-5.4-mini"},
	}})
	svc := &OpenAIGatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(ctx, &groupID, "public-model", PlatformOpenAI)

	require.True(t, diag.HasModelSupport, "the allowed first path must remain schedulable")
	require.False(t, diag.PolicyBlocked, "a blocked path after an allowed path must not report a policy denial")
}

func TestGatewayDiagnoseModelAvailability_BlockedPathAfterAllowedPathKeepsSupport(t *testing.T) {
	groupID := int64(55)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID: 1, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
				AccountGroups: []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{"model_mapping": map[string]any{
					"public-model": "gpt-5.6-sol",
				}},
			},
			{
				ID: 2, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
				AccountGroups: []AccountGroup{{GroupID: groupID}},
				Credentials: map[string]any{"model_mapping": map[string]any{
					"public-model": "gpt-5.4-mini",
				}},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	ctx := WithCurrentGroupModelAccess(context.Background(), &Group{ModelsListConfig: GroupModelsListConfig{
		BlockedModels: []string{"gpt-5.4-mini"},
	}})
	svc := &GatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(ctx, &groupID, "public-model", PlatformOpenAI)

	require.True(t, diag.HasModelSupport, "the allowed first path must remain schedulable")
	require.False(t, diag.PolicyBlocked, "a blocked path after an allowed path must not report a policy denial")
}

func TestOpenAIDiagnoseModelAvailability_OAuthImageIgnoresInternalModelBlock(t *testing.T) {
	groupID := int64(53)
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{
			{
				ID: 1, Platform: PlatformOpenAI, Type: AccountTypeOAuth, Status: StatusActive, Schedulable: true,
				AccountGroups: []AccountGroup{{GroupID: groupID}},
			},
		},
		accountsByID: map[int64]*Account{},
	}
	ctx := WithCurrentGroupModelAccess(context.Background(), &Group{ModelsListConfig: GroupModelsListConfig{
		BlockedModels: []string{openAIImagesResponsesMainModel},
	}})
	svc := &OpenAIGatewayService{accountRepo: repo, cfg: testConfig()}

	diag := svc.DiagnoseModelAvailabilityForPlatform(ctx, &groupID, "gpt-image-2", PlatformOpenAI)

	require.True(t, diag.HasAccountsInPool)
	require.True(t, diag.HasModelSupport)
	require.False(t, diag.PolicyBlocked)
}

func TestFilterModelsByGroupAccessHidesHaikuWhenMessagesTargetIsBlocked(t *testing.T) {
	groupID := int64(53)
	group := &Group{
		ID: groupID, Platform: PlatformOpenAI, AllowMessagesDispatch: true,
		ModelsListConfig:            GroupModelsListConfig{BlockedModels: []string{"gpt-5.4-mini"}},
		MessagesDispatchModelConfig: OpenAIMessagesDispatchModelConfig{HaikuMappedModel: "gpt-5.4-mini"},
	}
	repo := &mockAccountRepoForPlatform{
		accounts: []Account{{
			ID: 1, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true,
			AccountGroups: []AccountGroup{{GroupID: groupID}},
		}},
		accountsByID: map[int64]*Account{},
	}
	svc := &GatewayService{
		accountRepo: repo,
		groupRepo:   &groupRepoStubForAdmin{getByIDByID: map[int64]*Group{groupID: group}},
		cfg:         testConfig(),
	}
	ctx := WithCurrentGroupModelAccess(context.Background(), group)

	models := svc.FilterModelsByGroupAccess(ctx, &groupID, PlatformOpenAI, []string{"claude-haiku-4-5", "gpt-5.6-sol"})

	require.Equal(t, []string{"gpt-5.6-sol"}, models)
}

// compositePoolModelsListService 构建模型归属解析为官方 v0.2.28 账号池（无单一目标
// 平台）的组合分组，分组带有非空黑名单以启用模型列表过滤。
func compositePoolModelsListService(groupID int64, candidates []string, accounts ...Account) (*GatewayService, context.Context) {
	group := &Group{
		ID:               groupID,
		Platform:         PlatformComposite,
		ModelsListConfig: GroupModelsListConfig{BlockedModels: []string{"unused-blocked-model"}},
	}
	for i := range accounts {
		accounts[i].Type = AccountTypeAPIKey
		accounts[i].Status = StatusActive
		accounts[i].Schedulable = true
		accounts[i].AccountGroups = []AccountGroup{{GroupID: groupID}}
	}
	resolver := NewCompositeRouteResolver(nil)
	resolver.SetModelOwnershipResolver(func(context.Context, int64, string) (CompositeModelOwnership, error) {
		return CompositeModelOwnership{
			Matched:               true,
			CandidatePlatforms:    candidates,
			RequiredClaimStrength: CompositeClaimExplicit,
		}, nil
	})
	svc := &GatewayService{
		accountRepo:       &mockAccountRepoForPlatform{accounts: accounts, accountsByID: map[int64]*Account{}},
		groupRepo:         &groupRepoStubForAdmin{getByIDByID: map[int64]*Group{groupID: group}},
		cfg:               testConfig(),
		compositeResolver: resolver,
	}
	return svc, WithCurrentGroupModelAccess(context.Background(), group)
}

func mappedAccount(id int64, platform string, model string) Account {
	return Account{ID: id, Platform: platform, Credentials: map[string]any{
		"model_mapping": map[string]any{model: model},
	}}
}

// 账号池决策没有单一目标平台：按候选池中可服务 /v1beta 的平台诊断，只有 OpenAI
// 账号支持的模型不能留在 Gemini 列表里。
func TestFilterModelsByGroupAccessDiagnosesCompositePoolOnGeminiCapableCandidates(t *testing.T) {
	groupID := int64(54)
	svc, ctx := compositePoolModelsListService(groupID,
		[]string{PlatformGemini, PlatformOpenAI},
		mappedAccount(1, PlatformOpenAI, "pool-openai-only"),
		mappedAccount(2, PlatformGemini, "pool-gemini-served"),
	)

	models := svc.FilterModelsByGroupAccess(ctx, &groupID, PlatformGemini, []string{"pool-openai-only", "pool-gemini-served"})

	require.Equal(t, []string{"pool-gemini-served"}, models)
}

// 候选池里没有可服务 /v1beta 的平台时退回列表平台诊断，与升级前未解析模型的行为
// 一致：由 Gemini 账号池诊断，只有 OpenAI 账号支持的模型被隐藏，而不是因空诊断入
// 参被保留；分组里完全没有 Gemini 账号时与升级前一样不做支持性隐藏。
func TestFilterModelsByGroupAccessFallsBackToListingPlatformForPoolWithoutGeminiCandidate(t *testing.T) {
	groupID := int64(55)
	ctx := WithCurrentGroupModelAccess(context.Background(), &Group{
		ID:               groupID,
		Platform:         PlatformComposite,
		ModelsListConfig: GroupModelsListConfig{BlockedModels: []string{"unused-blocked-model"}},
	})

	withGeminiAccount, _ := compositePoolModelsListService(groupID,
		[]string{PlatformOpenAI, PlatformDeepseek},
		mappedAccount(1, PlatformOpenAI, "pool-openai-only"),
		mappedAccount(2, PlatformGemini, "gemini-other"),
	)
	withoutGeminiAccount, _ := compositePoolModelsListService(groupID,
		[]string{PlatformOpenAI, PlatformDeepseek},
		mappedAccount(1, PlatformOpenAI, "pool-openai-only"),
	)

	models := withGeminiAccount.FilterModelsByGroupAccess(ctx, &groupID, PlatformGemini, []string{"pool-openai-only", "gemini-other"})
	require.Equal(t, []string{"gemini-other"}, models)

	models = withoutGeminiAccount.FilterModelsByGroupAccess(ctx, &groupID, PlatformGemini, []string{"pool-openai-only"})
	require.Equal(t, []string{"pool-openai-only"}, models)
}

func retryAfterTestAccount(id int64, platform string, groupID int64, cooldown time.Duration) Account {
	acc := Account{
		ID:            id,
		Platform:      platform,
		Status:        StatusActive,
		Schedulable:   true,
		AccountGroups: []AccountGroup{{GroupID: groupID}},
		Credentials: map[string]any{
			"model_mapping": map[string]any{"claude-opus-4-8": "claude-opus-4-8"},
		},
	}
	if cooldown > 0 {
		until := time.Now().Add(cooldown)
		acc.RateLimitResetAt = &until
	}
	return acc
}

func TestDiagnoseModelAvailability_RetryAfterHint(t *testing.T) {
	groupID := int64(44)
	tests := []struct {
		name      string
		cooldowns []time.Duration
		want      func(t *testing.T, seconds int)
	}{
		{
			name:      "mixed pool with runtime-filtered account omits hint",
			cooldowns: []time.Duration{0, 2 * time.Hour},
			want:      func(t *testing.T, s int) { require.Equal(t, 0, s) },
		},
		{
			name:      "all cooling picks earliest",
			cooldowns: []time.Duration{90 * time.Second, 2 * time.Hour},
			want:      func(t *testing.T, s int) { require.InDelta(t, 90, s, 2) },
		},
		{
			name:      "all cooling is capped at the default maximum",
			cooldowns: []time.Duration{2 * time.Hour, 3 * time.Hour},
			want:      func(t *testing.T, s int) { require.Equal(t, DownstreamRetryAfterMaxSeconds(nil), s) },
		},
	}
	for _, tt := range tests {
		t.Run("anthropic/"+tt.name, func(t *testing.T) {
			repo := &mockAccountRepoForPlatform{accountsByID: map[int64]*Account{}}
			for i, c := range tt.cooldowns {
				repo.accounts = append(repo.accounts, retryAfterTestAccount(int64(i+1), PlatformAnthropic, groupID, c))
			}
			svc := &GatewayService{accountRepo: repo, cfg: testConfig(), schedulerSnapshot: &SchedulerSnapshotService{}}
			diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), &groupID, "claude-opus-4-8", PlatformAnthropic)
			require.True(t, diag.HasModelSupport)
			tt.want(t, diag.RetryAfterSeconds)
		})
		t.Run("openai/"+tt.name, func(t *testing.T) {
			repo := &mockAccountRepoForPlatform{accountsByID: map[int64]*Account{}}
			for i, c := range tt.cooldowns {
				repo.accounts = append(repo.accounts, retryAfterTestAccount(int64(i+1), PlatformOpenAI, groupID, c))
			}
			svc := &OpenAIGatewayService{accountRepo: repo, cfg: testConfig(), schedulerSnapshot: &SchedulerSnapshotService{}}
			diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), &groupID, "claude-opus-4-8", PlatformOpenAI)
			require.True(t, diag.HasModelSupport)
			tt.want(t, diag.RetryAfterSeconds)
		})
	}
}

func TestDiagnoseModelAvailability_OpenAITransientCooldownContributesRetryAfter(t *testing.T) {
	groupID := int64(45)
	now := time.Now()

	t.Run("all supporting accounts transiently cooled reports shortest cooldown", func(t *testing.T) {
		acc1 := retryAfterTestAccount(1, PlatformOpenAI, groupID, 0)
		acc2 := retryAfterTestAccount(2, PlatformOpenAI, groupID, 0)
		repo := &mockAccountRepoForPlatform{
			accounts:     []Account{acc1, acc2},
			accountsByID: map[int64]*Account{1: &acc1, 2: &acc2},
		}
		svc := &OpenAIGatewayService{accountRepo: repo, cfg: testConfig(), schedulerSnapshot: &SchedulerSnapshotService{}}
		// Account 1: streak 2 -> 10s cooldown
		svc.recordOpenAIAccountModelTransientFailure(&acc1, "claude-opus-4-8", now)
		svc.recordOpenAIAccountModelTransientFailure(&acc1, "claude-opus-4-8", now)
		// Account 2: streak 3 -> 45s cooldown
		svc.recordOpenAIAccountModelTransientFailure(&acc2, "claude-opus-4-8", now)
		svc.recordOpenAIAccountModelTransientFailure(&acc2, "claude-opus-4-8", now)
		svc.recordOpenAIAccountModelTransientFailure(&acc2, "claude-opus-4-8", now)

		diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), &groupID, "claude-opus-4-8", PlatformOpenAI)
		require.True(t, diag.HasAccountsInPool)
		require.True(t, diag.HasModelSupport)
		require.InDelta(t, 10, diag.RetryAfterSeconds, 2)
	})

	t.Run("mixed pool with an uncooled supporting account omits retry-after", func(t *testing.T) {
		acc1 := retryAfterTestAccount(1, PlatformOpenAI, groupID, 0)
		acc2 := retryAfterTestAccount(2, PlatformOpenAI, groupID, 0)
		repo := &mockAccountRepoForPlatform{
			accounts:     []Account{acc1, acc2},
			accountsByID: map[int64]*Account{1: &acc1, 2: &acc2},
		}
		svc := &OpenAIGatewayService{accountRepo: repo, cfg: testConfig(), schedulerSnapshot: &SchedulerSnapshotService{}}
		svc.recordOpenAIAccountModelTransientFailure(&acc1, "claude-opus-4-8", now)
		svc.recordOpenAIAccountModelTransientFailure(&acc1, "claude-opus-4-8", now)

		diag := svc.DiagnoseModelAvailabilityForPlatform(context.Background(), &groupID, "claude-opus-4-8", PlatformOpenAI)
		require.True(t, diag.HasModelSupport)
		require.Zero(t, diag.RetryAfterSeconds)
	})

	t.Run("cached snapshot recomputes transient retry-after live without extra DB queries", func(t *testing.T) {
		acc1 := retryAfterTestAccount(1, PlatformOpenAI, groupID, 0)
		countingRepo := &countingModelAvailabilityRepo{
			mockAccountRepoForPlatform: &mockAccountRepoForPlatform{
				accounts:     []Account{acc1},
				accountsByID: map[int64]*Account{1: &acc1},
			},
		}
		svc := &OpenAIGatewayService{accountRepo: countingRepo, cfg: testConfig(), schedulerSnapshot: &SchedulerSnapshotService{}}
		ctx := context.Background()

		// Streak 1: not cooled yet -> caches snapshot with 1 DB query.
		svc.recordOpenAIAccountModelTransientFailure(&acc1, "claude-opus-4-8", time.Now())
		diag1 := svc.DiagnoseModelAvailabilityForPlatform(ctx, &groupID, "claude-opus-4-8", PlatformOpenAI)
		require.True(t, diag1.HasModelSupport)
		require.Zero(t, diag1.RetryAfterSeconds)
		require.Equal(t, int64(1), countingRepo.calls.Load())

		// Streak 2 within cache TTL: live transient cooldown immediately reflects ~10s without another DB query.
		svc.recordOpenAIAccountModelTransientFailure(&acc1, "claude-opus-4-8", time.Now())
		diag2 := svc.DiagnoseModelAvailabilityForPlatform(ctx, &groupID, "claude-opus-4-8", PlatformOpenAI)
		require.True(t, diag2.HasModelSupport)
		require.InDelta(t, 10, diag2.RetryAfterSeconds, 2)
		require.Equal(t, int64(1), countingRepo.calls.Load())

		// Success clears transient cooldown within cache TTL: RetryAfter immediately drops to 0 without another DB query.
		svc.clearOpenAIAccountModelTransientState(acc1.ID, "claude-opus-4-8")
		diag3 := svc.DiagnoseModelAvailabilityForPlatform(ctx, &groupID, "claude-opus-4-8", PlatformOpenAI)
		require.True(t, diag3.HasModelSupport)
		require.Zero(t, diag3.RetryAfterSeconds)
		require.Equal(t, int64(1), countingRepo.calls.Load())
	})
}
