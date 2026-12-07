//go:build unit

package handler

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/custom/groupmodelaccess"
	middleware2 "github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

// 官方 v0.2.28 新增的 Codex /models 本地回退清单同样受分组模型黑名单约束：
// 被屏蔽的模型不得出现，且策略改写正文后不得沿用过滤前的 ETag 回 304。
func TestCodexModelsLocalFallbackHonorsGroupModelBlocklist(t *testing.T) {
	handler, upstream, groupID := newCodexModelsFailoverTestHandlerWithAccountCount(http.StatusServiceUnavailable, 1, 3)
	allowlist := service.GroupModelAllowlist{Enabled: true, Models: []string{"gpt-5.6-luna", "gpt-6.2-sol"}}
	unblocked := &service.Group{ID: groupID, Platform: service.PlatformOpenAI, ModelAllowlist: allowlist}
	blocked := &service.Group{
		ID:             groupID,
		Platform:       service.PlatformOpenAI,
		ModelAllowlist: allowlist,
		ModelsListConfig: service.GroupModelsListConfig{
			BlockedModels: []string{"gpt-6.2-sol"},
		},
	}

	// The source validator belongs to the unfiltered catalog.
	source := performCodexModelsRequestWithPolicy(t, handler, unblocked, "")
	require.Equal(t, http.StatusOK, source.Code, source.Body.String())
	sourceETag := source.Header().Get("ETag")
	require.NotEmpty(t, sourceETag)
	require.ElementsMatch(t, []string{"gpt-5.6-luna", "gpt-6.2-sol"}, codexHandlerManifestSlugs(t, source))

	recorder := performCodexModelsRequestWithPolicy(t, handler, blocked, sourceETag)

	require.Equal(t, http.StatusOK, recorder.Code, recorder.Body.String())
	require.Equal(t, []string{"gpt-5.6-luna"}, codexHandlerManifestSlugs(t, recorder))
	require.Empty(t, recorder.Header().Get("ETag"), "a policy-rewritten body must not carry the source ETag")
	require.NotEmpty(t, upstream.calls(), "the upstream must have been tried before the local fallback")
}

// performCodexModelsRequestWithPolicy mirrors the API key authentication
// bridge: the group policy is bound to the request before any route or model
// rewrite runs.
func performCodexModelsRequestWithPolicy(t *testing.T, handler *OpenAIGatewayHandler, group *service.Group, etag string) *httptest.ResponseRecorder {
	t.Helper()
	recorder := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(recorder)
	c.Request = httptest.NewRequest(http.MethodGet, "/v1/models?client_version=0.144.0", nil)
	if etag != "" {
		c.Request.Header.Set("If-None-Match", etag)
	}
	model, blocked, err := groupmodelaccess.BindAndInspectRequest(c.Request, group.ModelsListConfig.BlockedModels)
	require.NoError(t, err)
	require.False(t, blocked)
	require.Empty(t, model)
	c.Set(string(middleware2.ContextKeyAPIKey), &service.APIKey{GroupID: &group.ID, Group: group})

	handler.CodexModels(c)
	return recorder
}
