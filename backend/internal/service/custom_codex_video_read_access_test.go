package service

import (
	"bytes"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/custom/groupmodelaccess"
	"github.com/Wei-Shaw/sub2api/internal/pkg/openaivideo"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

// 官方 v0.2.30 的 Codex video_read 桥接在 Forward 入口即分流，不再经过
// openai_gateway_forward.go 里位于模型解析之后的既有守卫。本用例钉住：桥接
// 按账号映射解析出的实际发送模型仍受分组模型黑名单终检，拒绝发生在取令牌与
// 任何上游请求之前；未被策略命中的模型照常进入桥接。
func TestCustomCodexVideoReadBridgeEnforcesFinalModelAccess(t *testing.T) {
	gin.SetMode(gin.TestMode)

	videoBytes := testVideoMP4Bytes()
	const stagedFileID = "file_custom_model_access_000000a"

	newReqBody := func(model string) []byte {
		return []byte(`{
			"model": "` + model + `",
			"tools": [{"type": "video_read", "execution": "server"}],
			"input": [{
				"type": "message",
				"role": "user",
				"content": [
					{"type": "input_text", "text": "Check clip."},
					{"type": "input_video_reference", "execution": "server", "file_id": "` + stagedFileID + `"}
				]
			}]
		}`)
	}
	newOAuthAccount := func(id int64, mapping map[string]any) *Account {
		return &Account{
			ID:       id,
			Platform: PlatformOpenAI,
			Type:     AccountTypeOAuth,
			Credentials: map[string]any{
				"access_token":       "tok",
				"chatgpt_account_id": "acct_" + strconv.FormatInt(id, 10),
				"model_mapping":      mapping,
			},
		}
	}
	forward := func(t *testing.T, svc *OpenAIGatewayService, account *Account, model string, blockedModels []string) (*httptest.ResponseRecorder, *OpenAIForwardResult, error) {
		t.Helper()

		body := newReqBody(model)
		rec := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(rec)
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewReader(body))
		req = req.WithContext(openaivideo.WithFile(req.Context(), stagedFileID, videoBytes))
		req = req.WithContext(WithCurrentGroupModelAccess(req.Context(), &Group{ModelsListConfig: GroupModelsListConfig{
			BlockedModels: blockedModels,
		}}))
		c.Request = req

		result, err := svc.Forward(req.Context(), c, account, body)
		return rec, result, err
	}
	newService := func(upstream *scriptedVideoUpstream) *OpenAIGatewayService {
		cfg := &config.Config{}
		cfg.Gateway.CodexVideoReadBridgeEnabled = true
		return &OpenAIGatewayService{cfg: cfg, httpUpstream: upstream}
	}

	t.Run("account-mapped blocked model is rejected before any upstream request", func(t *testing.T) {
		upstream := &scriptedVideoUpstream{handler: func(req *http.Request, _ []byte, _ int) (*http.Response, error) {
			t.Fatalf("unexpected upstream request: %s %s", req.Method, req.URL.String())
			return nil, nil
		}}
		account := newOAuthAccount(21, map[string]any{"public-alias": "gpt-5.6-luna"})

		rec, result, err := forward(t, newService(upstream), account, "public-alias", []string{"gpt-5.6-luna"})

		require.Nil(t, result)
		require.ErrorIs(t, err, groupmodelaccess.ErrModelBlocked)
		require.Equal(t, http.StatusNotFound, rec.Code)
		require.Contains(t, rec.Body.String(), `"model_not_found"`)
		require.Contains(t, rec.Body.String(), "gpt-5.6-luna")
		require.Empty(t, upstream.snapshot())
	})

	t.Run("model outside the policy reaches the video bridge", func(t *testing.T) {
		upstream := &scriptedVideoUpstream{handler: func(*http.Request, []byte, int) (*http.Response, error) {
			return &http.Response{
				StatusCode: http.StatusTemporaryRedirect,
				Header:     http.Header{"Location": []string{"https://upstream.example.com/redirect"}},
				Body:       io.NopCloser(strings.NewReader("")),
			}, nil
		}}
		account := newOAuthAccount(22, map[string]any{"public-alias": "gpt-5.6-sol"})

		rec, _, err := forward(t, newService(upstream), account, "public-alias", []string{"gpt-5.6-luna"})

		require.Error(t, err)
		require.False(t, IsGroupModelBlockedError(err))
		require.Equal(t, http.StatusBadGateway, rec.Code)
		require.Len(t, upstream.snapshot(), 1)
	})
}
