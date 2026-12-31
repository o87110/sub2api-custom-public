from __future__ import annotations

import csv
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import validate_custom_thin_bridges as validator


LEDGER_HEADER = [
    "path", "initial_status", "decision", "expected_status", "category",
    "base_blob", "final_blob", "shadow_source", "shadow_target",
    "verification", "reason",
]


class ThinBridgeFixture:
    def __init__(
        self,
        bridge_path: str = "frontend/src/api/example.ts",
        base_content: str = "export const value = 1\n",
        candidate_content: str = "export const value = 2\n",
        kind: str = "dto",
        shadow_required: bool = False,
    ) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bridge_path = bridge_path
        self.kind = kind
        self.shadow_required = shadow_required
        self.target_path = "frontend/src/custom/example/implementation.ts"
        self._git("init", "-q")
        self._git("config", "user.email", "fixture@example.com")
        self._git("config", "user.name", "fixture")
        self._write(bridge_path, base_content)
        self._git("add", ".")
        self._git("commit", "-qm", "baseline")
        self.baseline = self._git("rev-parse", "HEAD").strip()

        self._write(bridge_path, candidate_content)
        self._write(self.target_path, "export const implementation = true\n")
        self._git("add", ".")
        self._git("commit", "-qm", "candidate")
        self.candidate_tree = self._git("rev-parse", "HEAD^{tree}").strip()
        additions, deletions, _ = self._git(
            "diff", "--numstat", self.baseline, self.candidate_tree, "--", bridge_path,
        ).strip().split("\t", 2)
        self.additions = int(additions)
        self.deletions = int(deletions)
        self.write_ledger(include_bridge=True)
        self.write_shadow(include_relation=shadow_required)
        self.write_contract()

    def close(self) -> None:
        self.temp.cleanup()

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout

    def _write(self, path: str, content: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _write_tsv(self, path: str, header: list[str], rows: list[list[object]]) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
            writer.writerow(header)
            writer.writerows(rows)

    def write_ledger(self, include_bridge: bool) -> None:
        rows = []
        if include_bridge:
            rows.append([
                self.bridge_path, "M", "keep", "M", "official-thin-bridge",
                "base", "final", "-", "-", "fixture", "fixture",
            ])
        self._write_tsv(".github/custom-upstream-delta.tsv", LEDGER_HEADER, rows)

    def write_shadow(self, include_relation: bool) -> None:
        content = "# source\ttarget\n"
        if include_relation:
            content += f"{self.bridge_path}\t{self.target_path}\n"
        self._write(".github/upstream-shadowed-sources.tsv", content)

    def write_contract(
        self,
        *,
        include_bridge: bool = True,
        additions: int | None = None,
        deletions: int | None = None,
        baseline_budget_overrides: str = "-",
        extra_rows: list[list[object]] | None = None,
    ) -> None:
        rows = []
        if include_bridge:
            rows.append([
                self.bridge_path,
                self.kind,
                str(self.shadow_required).lower(),
                self.additions if additions is None else additions,
                self.deletions if deletions is None else deletions,
                baseline_budget_overrides,
            ])
        rows.extend(extra_rows or [])
        rows.sort(key=lambda row: str(row[0]))
        self._write_tsv(
            ".github/custom-thin-bridge-contract.tsv",
            validator.CONTRACT_HEADER,
            rows,
        )

    def args(self):
        return validator.parse_args([
            "--repo-root", str(self.root),
            "--baseline", self.baseline,
            "--candidate-tree", self.candidate_tree,
        ])


class ThinBridgeContractTests(unittest.TestCase):
    def fixture(self, **kwargs) -> ThinBridgeFixture:
        fixture = ThinBridgeFixture(**kwargs)
        self.addCleanup(fixture.close)
        return fixture

    def test_affiliate_reversal_routes_have_an_exact_two_post_call_budget(self) -> None:
        calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[
            "backend/internal/server/routes/admin.go"
        ]
        self.assertEqual(
            calls.count(("registerAffiliateRoutes", "affiliates.POST")),
            2,
        )

    def test_accepts_an_exact_dto_contract(self) -> None:
        fixture = self.fixture()
        validator.validate(fixture.args())

    def test_rejects_a_bridge_missing_from_the_contract(self) -> None:
        fixture = self.fixture()
        fixture.write_contract(include_bridge=False)
        with self.assertRaisesRegex(validator.ContractError, "contract/ledger mismatch"):
            validator.validate(fixture.args())

    def test_accepts_an_absent_forward_compatible_contract_path(self) -> None:
        fixture = self.fixture()
        fixture.write_contract(extra_rows=[[
            "frontend/src/api/future.ts", "dto", "false", 1, 0, "-",
        ]])
        validator.validate(fixture.args())

    def test_rejects_a_present_unledgered_contract_path(self) -> None:
        fixture = self.fixture()
        fixture.write_contract(extra_rows=[[
            fixture.target_path, "dto", "false", 1, 0, "-",
        ]])
        with self.assertRaisesRegex(validator.ContractError, "active_extra"):
            validator.validate(fixture.args())

    def test_rejects_a_required_shadow_mapping(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/ExampleView.vue",
            base_content="<template />\n",
            candidate_content="<template><CustomView /></template>\n",
            kind="view",
            shadow_required=True,
        )
        fixture.write_shadow(include_relation=False)
        with self.assertRaisesRegex(validator.ContractError, "requires an exact shadow mapping"):
            validator.validate(fixture.args())

    def test_rejects_an_inexact_line_budget(self) -> None:
        fixture = self.fixture()
        fixture.write_contract(additions=fixture.additions + 1)
        with self.assertRaisesRegex(validator.ContractError, "line budget mismatch"):
            validator.validate(fixture.args())

    def test_accepts_an_exact_budget_override_for_the_baseline_commit(self) -> None:
        fixture = self.fixture()
        fixture.write_contract(
            additions=fixture.additions + 1,
            baseline_budget_overrides=(
                f"{fixture.baseline}:{fixture.additions}:{fixture.deletions}"
            ),
        )
        validator.validate(fixture.args())

    def test_rejects_a_malformed_baseline_budget_override(self) -> None:
        fixture = self.fixture()
        fixture.write_contract(baseline_budget_overrides="not-a-commit:1:2")
        with self.assertRaisesRegex(validator.ContractError, "invalid baseline budget override"):
            validator.validate(fixture.args())

    def test_accepts_an_exact_baseline_call_surface_override(self) -> None:
        fixture = self.fixture(
            candidate_content="export const value = helper()\n",
            kind="delegate",
            shadow_required=True,
        )
        override = {
            (fixture.baseline, fixture.bridge_path): (("<top-level>", "helper"),),
        }
        with patch.object(validator, "BASELINE_DELEGATE_VIEW_CALL_DELTAS", override):
            validator.validate(fixture.args())

    def test_upgrade_adds_overlapping_official_and_custom_call_counts(self) -> None:
        main_content = "func bridge() {\n    helper()\n}\n"
        official_content = "func bridge() {\n    helper()\n    helper()\n}\n"
        candidate_content = "func bridge() {\n    helper()\n    helper()\n    helper()\n}\n"
        fixture = self.fixture(
            bridge_path="backend/internal/handler/example.go",
            base_content=main_content,
            candidate_content=candidate_content,
            kind="delegate",
            shadow_required=True,
        )
        fixture._write(fixture.bridge_path, official_content)
        fixture._git("add", ".")
        fixture._git("commit", "-qm", "official")
        official_commit = fixture._git("rev-parse", "HEAD").strip()
        row = validator.ContractRow(
            fixture.bridge_path, "delegate", True, fixture.additions,
            fixture.deletions, (),
        )
        overrides = {
            (official_commit, fixture.bridge_path): (("bridge", "helper"),),
        }
        with patch.object(validator, "BASELINE_DELEGATE_VIEW_CALL_DELTAS", overrides):
            validator.validate_delegate_view_structure(
                row, fixture.baseline, main_content, candidate_content, {4},
                custom_baseline=True,
                upgrade_baseline_commit=official_commit,
                repo_root_for_structure=fixture.root,
            )
            with self.assertRaisesRegex(validator.ContractError, "unapproved executable call"):
                validator.validate_delegate_view_structure(
                    row, fixture.baseline, main_content,
                    candidate_content.replace("    helper()\n}\n", "    helper()\n    helper()\n}\n"),
                    {4, 5}, custom_baseline=True,
                    upgrade_baseline_commit=official_commit,
                    repo_root_for_structure=fixture.root,
                )

    def test_payment_config_call_override_is_bound_to_reviewed_vendor_commits(self) -> None:
        path = "backend/internal/service/payment_config_service.go"
        previous = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("c043c24774228ba891ddf90d783aa6dc7d0855b5", path)
        ]
        current = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("f0e7a9c7a23a7d02fb159b62fa809621eb0475a6", path)
        ]
        target = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("155c494964c3ea6ecc31f52679525c1034bf0f16", path)
        ]
        next_target = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("29009f0b2ea14edf3b11ae2564fb617ff91a03b4", path)
        ]
        latest_target = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("93c32fa1a2450351561abc46156d2e28cb5f74ca", path)
        ]
        self.assertEqual(previous, current)
        self.assertEqual(current, target)
        self.assertEqual(target, next_target)
        self.assertEqual(next_target, latest_target)
        self.assertNotIn(("UpdatePaymentConfig", "setPaymentConfigValue"), latest_target)

    def test_v0176_v0177_v0178_web_search_control_flow_is_bound_to_exact_vendor_commits(self) -> None:
        path = "backend/internal/handler/gateway_web_search.go"
        approved = validator.BASELINE_DELEGATE_VIEW_CONTROL[
            ("e803e3851c0a7e222cfadeafad7b8636ab959d11", path)
        ]
        current = validator.BASELINE_DELEGATE_VIEW_CONTROL[
            ("073e92d17178a1ccdb0a27017f572f10c9c7ab62", path)
        ]
        latest = validator.BASELINE_DELEGATE_VIEW_CONTROL[
            ("e0c48a19ed794a565e3858662520afe0a1f9f0ba", path)
        ]
        self.assertEqual(approved, current)
        self.assertEqual(current, latest)
        self.assertIn(
            (
                "WebSearch",
                "if service.IsGroupModelBlockedError(err) {",
            ),
            approved,
        )
        self.assertIn(
            (
                "doGrokNativeWebSearch",
                'if upstreamModel == "" {',
            ),
            approved,
        )
        self.assertIn(
            (
                "doGrokNativeWebSearch",
                "if !enforceGroupModelAccess(c, upstreamModel) {",
            ),
            approved,
        )
        self.assertIn(
            (
                "WebSearch",
                "if decision := h.checkSecurityAudit(c, reqLog, apiKey, subject, service.ContentModerationProtocolOpenAIChat, xai.DefaultTextModel, auditBody); decision != nil && !decision.AllowNextStage {",
            ),
            approved,
        )
        self.assertIn(
            (
                "extractGrokWebSearchSources",
                'if item.Get("type").String() == "web_search_call" {',
            ),
            approved,
        )
        self.assertNotIn(
            ("e803e3851c0a7e222cfadeafad7b8636ab959d11", "some/other/file.go"),
            validator.BASELINE_DELEGATE_VIEW_CONTROL,
        )

    def test_v0176_v0177_v0178_payment_config_call_surface_is_bound_to_exact_vendor_commits(self) -> None:
        path = "backend/internal/service/payment_config_service.go"
        approved = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("e803e3851c0a7e222cfadeafad7b8636ab959d11", path)
        ]
        current = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("073e92d17178a1ccdb0a27017f572f10c9c7ab62", path)
        ]
        latest = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("e0c48a19ed794a565e3858662520afe0a1f9f0ba", path)
        ]
        self.assertEqual(approved, current)
        self.assertEqual(current, latest)
        self.assertEqual(
            approved,
            (
                ("GetPaymentConfig", "fmt.Errorf"),
                ("GetPaymentConfig", "paymentchannels.ParseChannelSettings"),
                ("UpdatePaymentConfig", "err.Error"),
                ("UpdatePaymentConfig", "infraerrors.BadRequest"),
                ("UpdatePaymentConfig", "paymentchannels.SerializeChannelSettings"),
            ),
        )

    def test_v0177_v0178_openai_scheduling_approvals_are_bound_to_exact_vendor_commits(self) -> None:
        path = "backend/internal/service/openai_gateway_scheduling.go"
        previous_calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("073e92d17178a1ccdb0a27017f572f10c9c7ab62", path)
        ]
        current_calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("e0c48a19ed794a565e3858662520afe0a1f9f0ba", path)
        ]
        previous_control = validator.BASELINE_DELEGATE_VIEW_CONTROL[
            ("073e92d17178a1ccdb0a27017f572f10c9c7ab62", path)
        ]
        current_control = validator.BASELINE_DELEGATE_VIEW_CONTROL[
            ("e0c48a19ed794a565e3858662520afe0a1f9f0ba", path)
        ]

        self.assertEqual(previous_calls, current_calls)
        self.assertEqual(previous_control, current_control)
        self.assertIn(
            (
                "isOpenAICompatibleAccountEligibleForRequestBeforeProfit",
                "modelAccessBlocksOpenAIAccount",
            ),
            current_calls,
        )
        self.assertIn(
            (
                "resolveOpenAIAccountModelForAccess",
                "if requireCompact {",
            ),
            current_control,
        )

    def test_v020_binds_unchanged_and_reviewed_changed_sources(self) -> None:
        previous = "2ac784c51a5d0925b324efef2ba6b3446c364781"
        current = "aa236488351eb71e120fc2b6fb32e36b0374c918"

        for path in (
            "backend/internal/handler/gateway_web_search.go",
            "backend/internal/handler/openai_codex_models_handler.go",
            "backend/internal/service/openai_gateway_scheduling.go",
            "backend/internal/service/payment_config_service.go",
        ):
            self.assertEqual(
                validator.BASELINE_DELEGATE_VIEW_CONTROL[(previous, path)],
                validator.BASELINE_DELEGATE_VIEW_CONTROL[(current, path)],
            )
        for path in (
            "backend/internal/handler/openai_codex_models_handler.go",
            "backend/internal/service/grok_audio.go",
            "backend/internal/service/openai_gateway_scheduling.go",
            "backend/internal/service/payment_config_service.go",
        ):
            self.assertEqual(
                validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(previous, path)],
                validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(current, path)],
            )

        self.assertEqual(
            (
                ("classifyNoAccountErrorFromGin", "if c != nil {"),
                ("classifyNoAccountErrorFromGin", "if classification.LocalPolicyDenied {"),
                ("classifyNoAccountErrorFromGin", "} else if classification.ModelNotFound {"),
            ),
            validator.BASELINE_DELEGATE_VIEW_CONTROL[
                (current, "backend/internal/handler/no_account_error.go")
            ],
        )
        self.assertEqual(
            validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
                (previous, "backend/internal/handler/openai_gateway_handler.go")
            ],
            validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
                (current, "backend/internal/handler/openai_gateway_handler.go")
            ],
        )
        self.assertEqual(
            (("forwardAsChatCompletions", "enforceResolvedModelAccess"),),
            validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
                (current, "backend/internal/service/openai_gateway_chat_completions.go")
            ],
        )
        self.assertEqual(
            ((
                "forwardAsChatCompletions",
                "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {",
            ),),
            validator.BASELINE_DELEGATE_VIEW_CONTROL[
                (current, "backend/internal/service/openai_gateway_chat_completions.go")
            ],
        )

    def test_current_upgrade_approves_chat_completion_error_bridge_calls(self) -> None:
        calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[
            "backend/internal/service/openai_gateway_chat_completions.go"
        ]

        self.assertEqual(
            2,
            calls.count(("forwardAsChatCompletions", "err.Error")),
        )
        self.assertEqual(
            2,
            calls.count(("forwardAsChatCompletions", "writeChatCompletionsError")),
        )

    def test_current_upgrade_approves_raw_chat_completion_error_bridge_calls(self) -> None:
        calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[
            "backend/internal/service/openai_gateway_chat_completions_raw.go"
        ]

        self.assertEqual(
            3,
            calls.count(("forwardAsRawChatCompletions", "err.Error")),
        )
        self.assertEqual(
            3,
            calls.count(
                ("forwardAsRawChatCompletions", "writeChatCompletionsError")
            ),
        )

    def test_current_upgrade_approves_anthropic_raw_chat_error_bridge_calls(self) -> None:
        calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[
            "backend/internal/service/openai_gateway_messages_chat_fallback.go"
        ]

        self.assertEqual(
            3,
            calls.count(
                ("forwardAnthropicViaRawChatCompletions", "err.Error")
            ),
        )
        self.assertEqual(
            3,
            calls.count(
                ("forwardAnthropicViaRawChatCompletions", "writeAnthropicError")
            ),
        )

    def test_v021_gateway_approvals_exclude_official_error_helpers(self) -> None:
        current = "578785ee7fb35030b094b69624efe25670a36f5f"
        calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            (current, "backend/internal/handler/gateway_handler.go")
        ]

        self.assertNotIn(("errorResponse", "h.errorResponseWithCode"), calls)
        self.assertNotIn(
            ("handleConcurrencyError", "h.handleStreamingAwareErrorWithCode"),
            calls,
        )
        self.assertNotIn(
            ("handleStreamingAwareError", "h.handleStreamingAwareErrorWithCode"),
            calls,
        )
        self.assertIn(
            ("Messages", "service.ContextWithSelectionGroupModelAccess"),
            calls,
        )

    def test_v021_binds_unchanged_and_reviewed_changed_sources(self) -> None:
        previous = "aa236488351eb71e120fc2b6fb32e36b0374c918"
        current = "578785ee7fb35030b094b69624efe25670a36f5f"
        for path in (
            "backend/internal/service/openai_gateway_scheduling.go",
            "backend/internal/service/payment_config_service.go",
        ):
            self.assertEqual(
                validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(previous, path)],
                validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(current, path)],
            )
        for path in (
            "backend/internal/handler/gateway_web_search.go",
            "backend/internal/handler/no_account_error.go",
            "backend/internal/service/openai_gateway_scheduling.go",
            "backend/internal/service/payment_config_service.go",
        ):
            self.assertEqual(
                validator.BASELINE_DELEGATE_VIEW_CONTROL[(previous, path)],
                validator.BASELINE_DELEGATE_VIEW_CONTROL[(current, path)],
            )

        gemini_path = "backend/internal/handler/gemini_v1beta_handler.go"
        official_orchestration = (
            "customGeminiModelsList",
            "models = append(models, gemini.FallbackModel(modelID))",
        )
        self.assertIn(
            official_orchestration,
            validator.APPROVED_DELEGATE_VIEW_ORCHESTRATION[gemini_path],
        )
        self.assertNotIn(
            official_orchestration,
            validator.BASELINE_DELEGATE_VIEW_ORCHESTRATION[(current, gemini_path)],
        )
        self.assertNotIn(
            ("GeminiV1BetaListModels", "customGeminiModelsList"),
            validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(current, gemini_path)],
        )

    def test_v027_preserves_gemini_model_adapter_boundaries(self) -> None:
        helpers = validator.APPROVED_UPGRADE_NEW_BRIDGE_FUNCTIONS[
            "backend/internal/handler/gemini_v1beta_handler.go"
        ]
        self.assertEqual(
            helpers,
            frozenset({"appendUpstreamGeminiModels", "mergeGeminiModelLists"}),
        )
        calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            (
                "aea725f2ea644d5592d0bbb1d63b607efa7e200a",
                "backend/internal/handler/gemini_v1beta_handler.go",
            )
        ]
        for call in (
            ("GeminiV1BetaListModels", "apiKey.Group.ModelAllowlistEnabled"),
            ("GeminiV1BetaListModels", "filterUpstreamGeminiModelsBody"),
        ):
            self.assertIn(call, calls)
        for call in (
            ("GeminiV1BetaListModels", "append"),
            ("GeminiV1BetaListModels", "appendUpstreamGeminiModels"),
            ("GeminiV1BetaListModels", "gemini.DefaultModels"),
            ("GeminiV1BetaListModels", "gemini.FallbackModel"),
            (
                "GeminiV1BetaListModels",
                "h.geminiCompatService.AntigravityGeminiModelIDs",
            ),
            ("GeminiV1BetaListModels", "mergeGeminiModelLists"),
        ):
            self.assertNotIn(call, calls)
        control = validator.BASELINE_DELEGATE_VIEW_CONTROL[
            (
                "aea725f2ea644d5592d0bbb1d63b607efa7e200a",
                "backend/internal/handler/gemini_v1beta_handler.go",
            )
        ]
        for marker in (
            ("GeminiV1BetaListModels", "for _, id := range agModelIDs {"),
            (
                "GeminiV1BetaListModels",
                "if merged, ok := appendUpstreamGeminiModels(res.Body, agModels); ok {",
            ),
        ):
            self.assertIn(marker, control)
        orchestration = validator.BASELINE_DELEGATE_VIEW_ORCHESTRATION[
            (
                "aea725f2ea644d5592d0bbb1d63b607efa7e200a",
                "backend/internal/handler/gemini_v1beta_handler.go",
            )
        ]
        self.assertNotIn(
            (
                "GeminiV1BetaListModels",
                "agModels = append(agModels, gemini.FallbackModel(id))",
            ),
            orchestration,
        )
        antigravity_path = "backend/internal/service/antigravity_gateway_gemini.go"
        antigravity_calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            ("aea725f2ea644d5592d0bbb1d63b607efa7e200a", antigravity_path)
        ]
        self.assertNotIn(("ForwardGemini", "logger.LegacyPrintf"), antigravity_calls)
        self.assertNotIn(
            ("ForwardGemini", "resolveGeminiThinkingVariant"),
            antigravity_calls,
        )
        self.assertIn(
            ("ForwardGemini", "if !variantResolved {"),
            validator.BASELINE_DELEGATE_VIEW_CONTROL[
                ("aea725f2ea644d5592d0bbb1d63b607efa7e200a", antigravity_path)
            ],
        )

    def test_v0228_binds_reviewed_custom_deltas_to_the_exact_vendor(self) -> None:
        vendor = "aa5d53fe81509314f371d53e3b3aa6495ac88b00"
        gemini_path = "backend/internal/service/gemini_chat_completions_compat_service.go"
        retired_owner = ("forwardClaudeBodyAsChatCompletions", "enforceResolvedModelAccess")
        renamed_owner = ("forwardClaudeBodyAsOpenAI", "enforceResolvedModelAccess")
        guard = (
            "forwardClaudeBodyAsOpenAI",
            "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {",
        )
        # The official forwarder rename moves the guard registration with it;
        # the retired owner is neither approved nor carried over for v0.2.28.
        self.assertEqual(
            validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(vendor, gemini_path)],
            (renamed_owner,),
        )
        self.assertIn(
            guard,
            validator.BASELINE_DELEGATE_VIEW_CONTROL[(vendor, gemini_path)],
        )
        self.assertNotIn(
            retired_owner,
            validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(vendor, gemini_path)],
        )
        # Defaults keep their historical owner: only the exact Vendor identity
        # carries the renamed registration.
        self.assertIn(
            retired_owner,
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[gemini_path],
        )
        self.assertNotIn(
            renamed_owner,
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[gemini_path],
        )

        cache_key_call = (
            "DiagnoseModelAvailabilityForPlatform",
            "groupmodelaccess.AccessCacheKey",
        )
        model_availability_paths = {
            "backend/internal/service/gateway_model_availability.go",
            "backend/internal/service/openai_gateway_model_availability.go",
        }
        for availability_path in sorted(model_availability_paths):
            baseline_calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
                (vendor, availability_path)
            ].count(cache_key_call)
            self.assertEqual(
                (baseline_calls, validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[
                    availability_path
                ].count(cache_key_call)),
                (1, 0),
            )

        codex_path = "backend/internal/handler/openai_codex_models_handler.go"
        codex_baseline_calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[
            (vendor, codex_path)
        ]
        codex_default_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[codex_path]
        for call in (
            ("writeLocalCodexModelsFallback", "service.CodexModelsManifestPolicyETag"),
            ("writeLocalCodexModelsFallback", "service.ApplyCodexModelsManifestPolicy"),
        ):
            self.assertEqual(
                (codex_baseline_calls.count(call), codex_default_calls.count(call)),
                (1, 0),
            )
        fallback_guard = (
            "writeLocalCodexModelsFallback",
            "if !configured || manifest == nil || !service.ApplyCodexModelsManifestPolicy(c, manifest) {",
        )
        self.assertEqual(
            (
                validator.BASELINE_DELEGATE_VIEW_CONTROL[(vendor, codex_path)].count(fallback_guard),
                validator.APPROVED_DELEGATE_VIEW_CONTROL[codex_path].count(fallback_guard),
            ),
            (1, 0),
        )
        # Nothing else is registered for this Vendor identity.
        self.assertEqual(
            {path for commit, path in validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS if commit == vendor},
            {gemini_path, codex_path} | model_availability_paths,
        )

    def test_v0229_binds_the_official_policy_denied_call_to_the_exact_vendor(self) -> None:
        vendor = "b0d97176144fddc6e860a011bb43e10397650165"
        raw_path = "backend/internal/service/openai_gateway_chat_completions_raw.go"
        official_call = (
            "forwardAsRawChatCompletionsWithStartTime",
            "writeChatCompletionsError",
        )
        baseline_calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(vendor, raw_path)]
        default_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[raw_path]
        # The baseline entry is the default entry plus exactly one reviewed
        # official call; the default table itself is unchanged.
        self.assertEqual(
            (baseline_calls.count(official_call), default_calls.count(official_call)),
            (1, 0),
        )
        self.assertEqual(
            sorted(baseline_calls),
            sorted([*default_calls, official_call]),
        )
        # Nothing else is registered for this Vendor identity.
        self.assertEqual(
            {path for commit, path in validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS if commit == vendor},
            {raw_path},
        )
        self.assertEqual(
            [key for key in validator.BASELINE_DELEGATE_VIEW_CONTROL if key[0] == vendor],
            [],
        )
        self.assertEqual(
            [key for key in validator.BASELINE_UPGRADE_NEW_BRIDGE_FUNCTIONS if key[0] == vendor],
            [],
        )
        self.assertEqual(
            [key for key in validator.BASELINE_DELEGATE_VIEW_ORCHESTRATION if key[0] == vendor],
            [],
        )

    def test_v0234_limits_no_account_policy_attribution_to_the_exact_vendor(self) -> None:
        vendor = "73c6954c498473e98a166d2143d5653dae8458d3"
        path = "backend/internal/handler/no_account_error.go"
        fn = "classifyNoAccountErrorWithContext"
        call = (fn, "service.MarkOpsClientBusinessLimited")
        self.assertEqual(validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(vendor, path)], (call,))
        self.assertEqual(validator.BASELINE_DELEGATE_VIEW_CONTROL[(vendor, path)], (
            ("classifyNoAccountErrorFromGin", "if c != nil && c.Request != nil {"),
            (fn, "if c != nil {"),
            (fn, "if classification.LocalPolicyDenied {"),
            (fn, "} else if classification.ModelNotFound {"),
        ))
        self.assertNotIn(call, validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[path])
        for rules in (validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS, validator.BASELINE_DELEGATE_VIEW_CONTROL):
            self.assertEqual([key for key in rules if key[0] == vendor], [(vendor, path)])
            self.assertNotIn(("efc24fdc0bc22376cb0c5652960c4637269155b9", path), rules)

    def test_v0233_binds_openai_safety_threshold_to_the_exact_vendor(self) -> None:
        path = "backend/internal/service/content_moderation_openai_safety.go"
        vendor = "efc24fdc0bc22376cb0c5652960c4637269155b9"
        self.assertEqual(
            validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(vendor, path)],
            (("RecordOpenAISafetyEvent", "effectiveContentModerationConfigForUser"),),
        )
        self.assertNotIn(path, validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS)
        raw = "backend/internal/service/openai_gateway_chat_completions_raw.go"
        self.assertCountEqual(
            validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(vendor, raw)],
            [*validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[raw],
             ("forwardAsRawChatCompletionsWithStartTime", "writeChatCompletionsError")],
        )
        self.assertNotIn(("998890b2d8841464191cea06a297b27d39adb2f6", path), validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS)

    def test_v0230_binds_the_video_read_guard_calls_to_the_exact_vendor(self) -> None:
        vendor = "bbdd6de93857a7c3c1a678488f9a963ba4406896"
        forward_path = "backend/internal/service/openai_gateway_forward.go"
        guard_calls = (
            ("Forward", "String"),
            ("Forward", "gjson.GetBytes"),
            ("Forward", "resolveOpenAIForwardMappedModels"),
        )
        baseline_calls = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(vendor, forward_path)]
        default_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[forward_path]
        # The baseline entry is the default entry plus exactly the three reviewed
        # Custom guard calls; the default table itself is unchanged.
        self.assertEqual(
            [default_calls.count(call) for call in guard_calls],
            [0, 0, 0],
        )
        self.assertEqual(
            [baseline_calls.count(call) for call in guard_calls],
            [1, 1, 1],
        )
        self.assertEqual(
            sorted(baseline_calls),
            sorted([*default_calls, *guard_calls]),
        )
        # The guard keeps the default control-flow approval and nothing else is
        # registered for this Vendor identity.
        self.assertEqual(
            {path for commit, path in validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS if commit == vendor},
            {forward_path},
        )
        self.assertEqual(
            [key for key in validator.BASELINE_DELEGATE_VIEW_CONTROL if key[0] == vendor],
            [],
        )
        self.assertEqual(
            [key for key in validator.BASELINE_UPGRADE_NEW_BRIDGE_FUNCTIONS if key[0] == vendor],
            [],
        )
        self.assertEqual(
            [key for key in validator.BASELINE_DELEGATE_VIEW_ORCHESTRATION if key[0] == vendor],
            [],
        )

    def test_v024_groups_view_binds_official_column_slice_calls(self) -> None:
        calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[
            "frontend/src/views/admin/GroupsView.vue"
        ]
        control = validator.APPROVED_DELEGATE_VIEW_CONTROL[
            "frontend/src/views/admin/GroupsView.vue"
        ]

        self.assertEqual(calls.count(("<top-level>", "basic.slice")), 2)
        self.assertIn(("<top-level>", "if (!authStore.isSimpleMode) {"), control)
        self.assertIn(
            ("<top-level>", "if (authStore.isSimpleMode) return basic;"),
            control,
        )

    def test_v0213_approves_grok_x_search_model_access_calls(self) -> None:
        calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[
            "backend/internal/handler/gateway_web_search.go"
        ]
        for call in (
            ("doGrokNativeXSearch", "account.GetMappedModel"),
            ("doGrokNativeXSearch", "enforceGroupModelAccess"),
            ("doGrokNativeXSearch", "strings.TrimSpace"),
            ("doGrokNativeXSearch", "xai.ResolveDefaultTextModel"),
        ):
            self.assertIn(call, calls)

    def test_rejects_control_flow_in_a_dto_bridge(self) -> None:
        fixture = self.fixture(candidate_content="if (enabled) { value = 2 }\n", kind="dto")
        with self.assertRaisesRegex(validator.ContractError, "introduces control flow"):
            validator.validate(fixture.args())

    def test_rejects_a_high_risk_business_function_returning_to_a_view(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/user/PaymentView.vue",
            base_content="<template />\n",
            candidate_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "function attemptMobileQrFallback() { return false }\n"
                "</script>\n"
            ),
            kind="view",
            shadow_required=True,
        )
        with self.assertRaisesRegex(validator.ContractError, "high-risk business symbol"):
            validator.validate(fixture.args())

    def test_rejects_a_renamed_view_orchestrator(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/user/PaymentView.vue",
            base_content="<template />\n",
            candidate_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function orchestrateCheckout() {\n"
                "  for (const channel of channels) {\n"
                "    await retry(channel)\n"
                "  }\n"
                "}\n"
                "</script>\n"
            ),
            kind="view",
            shadow_required=True,
        )
        with self.assertRaisesRegex(validator.ContractError, "view bridge introduces orchestration"):
            validator.validate(fixture.args())

    def test_rejects_a_renamed_delegate_orchestrator(self) -> None:
        fixture = self.fixture(
            bridge_path="backend/internal/service/payment_order.go",
            base_content="package service\n",
            candidate_content=(
                "package service\n"
                "func orchestrateCheckout() {\n"
                "  for _, channel := range channels {\n"
                "    retry(channel)\n"
                "  }\n"
                "}\n"
            ),
            kind="delegate",
            shadow_required=True,
        )
        with self.assertRaisesRegex(validator.ContractError, "delegate bridge introduces orchestration"):
            validator.validate(fixture.args())

    def test_accepts_an_exactly_approved_orchestration_reference(self) -> None:
        fixture = self.fixture(
            bridge_path="backend/internal/service/payment_order.go",
            base_content=(
                "package service\n"
                "func Forward() {}\n"
            ),
            candidate_content=(
                "package service\n"
                "func Forward() {\n"
                "  fallbackModel()\n"
                "}\n"
            ),
            kind="delegate",
            shadow_required=True,
        )
        approved = (("Forward", "fallbackModel"),)
        approved_orchestration = (("Forward", "fallbackModel()"),)
        with (
            patch.dict(
                validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS,
                {fixture.bridge_path: approved},
            ),
            patch.dict(
                validator.APPROVED_DELEGATE_VIEW_ORCHESTRATION,
                {fixture.bridge_path: approved_orchestration},
            ),
        ):
            validator.validate(fixture.args())

    def test_rejects_a_renamed_view_conditional_orchestrator(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/user/PaymentView.vue",
            base_content="<template />\n",
            candidate_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function processCheckout() {\n"
                "  if (enabled) await submitOrder()\n"
                "  await confirmOrder()\n"
                "}\n"
                "</script>\n"
            ),
            kind="view",
            shadow_required=True,
        )
        with self.assertRaisesRegex(validator.ContractError, "view bridge introduces orchestration"):
            validator.validate(fixture.args())

    def test_rejects_a_new_multistep_view_helper_without_control_flow(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/user/PaymentView.vue",
            base_content="<template />\n",
            candidate_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function processCheckout() {\n"
                "  await submitOrder()\n"
                "  await confirmOrder()\n"
                "}\n"
                "</script>\n"
            ),
            kind="view",
            shadow_required=True,
        )
        with self.assertRaisesRegex(validator.ContractError, "unapproved new function"):
            validator.validate(fixture.args())

    def test_rejects_sequential_calls_added_to_an_existing_view_function(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/user/PaymentView.vue",
            base_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function processCheckout() {\n"
                "  await trackCheckout()\n"
                "}\n"
                "</script>\n"
            ),
            candidate_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function processCheckout() {\n"
                "  await trackCheckout()\n"
                "  await submitOrder()\n"
                "  await confirmOrder()\n"
                "}\n"
                "</script>\n"
            ),
            kind="view",
            shadow_required=True,
        )
        with self.assertRaisesRegex(validator.ContractError, "unapproved executable call"):
            validator.validate(fixture.args())

    def test_rejects_indirect_calls_added_to_an_existing_view_function(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/user/PaymentView.vue",
            base_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function processCheckout() {\n"
                "  await trackCheckout()\n"
                "}\n"
                "</script>\n"
            ),
            candidate_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function processCheckout() {\n"
                "  await trackCheckout()\n"
                "  await (submitOrder)()\n"
                "  await confirmOrder?.()\n"
                "}\n"
                "</script>\n"
            ),
            kind="view",
            shadow_required=True,
        )
        with self.assertRaisesRegex(validator.ContractError, "unapproved executable call"):
            validator.validate(fixture.args())

    def test_rejects_computed_calls_added_to_an_existing_view_function(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/user/PaymentView.vue",
            base_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function processCheckout() {\n"
                "  await trackCheckout()\n"
                "}\n"
                "</script>\n"
            ),
            candidate_content=(
                "<template />\n"
                "<script setup lang=\"ts\">\n"
                "async function processCheckout() {\n"
                "  await trackCheckout()\n"
                "  await actions[\"submitOrder\"]()\n"
                "  await actions[\"confirmOrder\"]()\n"
                "}\n"
                "</script>\n"
            ),
            kind="view",
            shadow_required=True,
        )
        with patch.dict(
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS,
            {fixture.bridge_path: ()},
        ):
            with self.assertRaisesRegex(validator.ContractError, "unapproved executable call"):
                validator.validate(fixture.args())

    def test_computed_call_surface_covers_conservative_variants(self) -> None:
        surface = validator.delegate_view_call_surface(
            "async function processCheckout() {\n"
            "  await actions[\"submitOrder\"]()\n"
            "  await (actions[dynamicKey])?.()\n"
            "  await actions[keys[0]]()\n"
            "  await actions[\n"
            "    nextAction\n"
            "  ]()\n"
            "}\n"
        )
        self.assertEqual(surface[("processCheckout", 'actions["submitOrder"]')], 1)
        self.assertEqual(surface[("processCheckout", "actions[dynamicKey]")], 1)
        self.assertEqual(surface[("processCheckout", "actions[nextAction]")], 1)
        self.assertEqual(surface[("processCheckout", "[<computed>]")], 1)

    def test_rejects_bare_vue_template_event_handlers(self) -> None:
        fixture = self.fixture(
            bridge_path="frontend/src/views/user/PaymentView.vue",
            base_content=(
                '<template><button @click="legacyHandler">Pay</button></template>\n'
            ),
            candidate_content=(
                '<template><button @click="submitOrder" '
                'v-on:keyup="confirmOrder">Pay</button></template>\n'
            ),
            kind="view",
            shadow_required=True,
        )
        with patch.dict(
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS,
            {fixture.bridge_path: ()},
        ):
            with self.assertRaisesRegex(validator.ContractError, "unapproved executable call"):
                validator.validate(fixture.args())

    def test_accepts_an_explicitly_approved_adapter_function(self) -> None:
        fixture = self.fixture(
            bridge_path="backend/internal/payment/load_balancer.go",
            base_content="package payment\n",
            candidate_content=(
                "package payment\n"
                "func instanceCoordinator() {\n"
                "  paymentchannels.NewInstanceCoordinator()\n"
                "}\n"
            ),
            kind="delegate",
            shadow_required=True,
        )
        approved = (("instanceCoordinator", "paymentchannels.NewInstanceCoordinator"),)
        with patch.dict(
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS,
            {fixture.bridge_path: approved},
        ):
            validator.validate(fixture.args())

    def test_rejects_an_extra_approved_delegate_call(self) -> None:
        fixture = self.fixture(
            bridge_path="backend/internal/payment/load_balancer.go",
            base_content="package payment\n",
            candidate_content=(
                "package payment\n"
                "func instanceCoordinator() {\n"
                "  paymentchannels.NewInstanceCoordinator()\n"
                "  paymentchannels.NewInstanceCoordinator()\n"
                "}\n"
            ),
            kind="delegate",
            shadow_required=True,
        )
        approved = (("instanceCoordinator", "paymentchannels.NewInstanceCoordinator"),)
        with patch.dict(
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS,
            {fixture.bridge_path: approved},
        ):
            with self.assertRaisesRegex(validator.ContractError, "unapproved executable call"):
                validator.validate(fixture.args())

    def test_rejects_a_missing_approved_delegate_call(self) -> None:
        fixture = self.fixture(
            bridge_path="backend/internal/payment/load_balancer.go",
            base_content="package payment\n",
            candidate_content=(
                "package payment\n"
                "func instanceCoordinator() {}\n"
            ),
            kind="delegate",
            shadow_required=True,
        )
        approved = (("instanceCoordinator", "paymentchannels.NewInstanceCoordinator"),)
        with patch.dict(
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS,
            {fixture.bridge_path: approved},
        ):
            with self.assertRaisesRegex(validator.ContractError, "missing an approved executable call"):
                validator.validate(fixture.args())

    def test_accepts_an_allowlisted_dto_projection_loop(self) -> None:
        fixture = self.fixture(
            bridge_path="backend/internal/handler/api_key_handler.go",
            base_content=(
                "package handler\n"
                "func (h *APIKeyHandler) GetAvailableGroups() {}\n"
            ),
            candidate_content=(
                "package handler\n"
                "func (h *APIKeyHandler) GetAvailableGroups() {\n"
                "  for i := range options {\n"
                "    _ = i\n"
                "  }\n"
                "}\n"
            ),
            kind="delegate",
            shadow_required=True,
        )
        with patch.dict(
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS,
            {fixture.bridge_path: ()},
        ):
            validator.validate(fixture.args())

    def test_admin_group_minimum_balance_bridge_is_explicitly_scoped(self) -> None:
        path = "backend/internal/service/admin_group.go"
        self.assertEqual(
            validator.APPROVED_NEW_BRIDGE_FUNCTIONS[path],
            frozenset({"checkGroupMinimumBalanceForUser"}),
        )

        approved_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[path]
        for call in (
            ("AdminUpdateAPIKeyGroupID", "s.checkGroupMinimumBalanceForUser"),
            ("ReplaceUserGroup", "s.checkGroupMinimumBalanceForUser"),
            ("checkGroupMinimumBalanceForUser", "s.userRepo.GetByID"),
            ("checkGroupMinimumBalanceForUser", "groupaccess.CheckMinimumBalance"),
        ):
            self.assertEqual(approved_calls.count(call), 1)

        approved_control = validator.APPROVED_DELEGATE_VIEW_CONTROL[path]
        self.assertIn(("ReplaceUserGroup", "if migrated > 0 {"), approved_control)
        self.assertIn(
            ("checkGroupMinimumBalanceForUser", "if group == nil || group.MinimumBalance <= 0 {"),
            approved_control,
        )

    def test_idempotency_execution_bridge_is_explicitly_scoped(self) -> None:
        path = "backend/internal/service/idempotency.go"
        approved_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[path]
        for call in (
            ("Execute", "idempotencyexecution.New"),
            ("Execute", "idempotencyexecution.WithContext"),
        ):
            self.assertEqual(approved_calls.count(call), 1)

        approved_control = validator.APPROVED_DELEGATE_VIEW_CONTROL[path]
        self.assertIn(("Execute", "if err != nil {"), approved_control)

    def test_manual_subscription_bulk_reset_eligibility_bridge_is_explicitly_scoped(self) -> None:
        path = "backend/internal/handler/admin/subscription_handler.go"
        self.assertIn(
            "UpdateCurrentCycleBulkResetEligibility",
            validator.APPROVED_NEW_BRIDGE_FUNCTIONS[path],
        )

        approved_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[path]
        for call in (
            (
                "UpdateCurrentCycleBulkResetEligibility",
                "h.bulkResetService.UpdateCurrentCycleManualEligibility",
            ),
            (
                "UpdateCurrentCycleBulkResetEligibility",
                "h.subscriptionService.GetByID",
            ),
            (
                "UpdateCurrentCycleBulkResetEligibility",
                "dto.UserSubscriptionFromServiceAdmin",
            ),
        ):
            self.assertEqual(approved_calls.count(call), 1)

        approved_control = validator.APPROVED_DELEGATE_VIEW_CONTROL[path]
        self.assertIn(
            (
                "UpdateCurrentCycleBulkResetEligibility",
                "if err != nil || subscriptionID <= 0 {",
            ),
            approved_control,
        )

        service_path = "backend/internal/service/subscription_service.go"
        self.assertIn(
            "AdminResetQuotaIfBulkEligible",
            validator.APPROVED_NEW_BRIDGE_FUNCTIONS[service_path],
        )
        self.assertIn(
            "InvalidateSubscriptionCachesAfterCycleMutation",
            validator.APPROVED_NEW_BRIDGE_FUNCTIONS[service_path],
        )
        service_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[service_path]
        for call in (
            ("AdminResetQuotaIfBulkEligible", "repo.ResetQuotaIfBulkEligible"),
            ("AdminResetQuotaIfBulkEligible", "s.invalidateSubscriptionCaches"),
            ("InvalidateSubscriptionCachesAfterCycleMutation", "s.invalidateSubscriptionCaches"),
        ):
            self.assertEqual(service_calls.count(call), 1)
        service_control = validator.APPROVED_DELEGATE_VIEW_CONTROL[service_path]
        self.assertIn(
            (
                "detectAssignSemanticConflict",
                "if existing.ManualBulkQuotaResetEnabled != input.AllowBulkQuotaReset {",
            ),
            service_control,
        )
        self.assertIn(
            (
                "AdminResetQuotaIfBulkEligible",
                "if err != nil {",
            ),
            service_control,
        )
        self.assertIn(
            (
                "AdminResetQuotaIfBulkEligible",
                "if result != nil {",
            ),
            service_control,
        )

        view_path = "frontend/src/views/admin/SubscriptionsView.vue"
        self.assertEqual(
            validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[view_path].count(
                ("<template:@updated>", "loadSubscriptions")
            ),
            1,
        )

    def test_payment_view_sold_out_refresh_bridge_is_explicitly_scoped(self) -> None:
        path = "frontend/src/views/user/PaymentView.vue"
        approved_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[path]
        for call in (
            ("<top-level>", "planAvailabilityError"),
            ("<top-level>", "synchronizePlanAvailability"),
            ("<top-level>", "paymentAPI.getCheckoutInfo"),
            ("<top-level>", "extractI18nErrorMessage"),
        ):
            self.assertEqual(approved_calls.count(call), 1)

        approved_control = validator.APPROVED_DELEGATE_VIEW_CONTROL[path]
        self.assertIn(("<top-level>", "if (availabilityError) {"), approved_control)
        self.assertIn(
            ("<top-level>", "} else if (apiErr.reason === 'TOO_MANY_PENDING') {"),
            approved_control,
        )
        self.assertIn(
            ("<top-level>", "if (selectedPlan.value?.id === planId) selectedPlan.value = null"),
            approved_control,
        )

    def test_content_moderation_user_ban_threshold_bridge_is_explicitly_scoped(self) -> None:
        path = "backend/internal/service/content_moderation.go"
        approved_calls = validator.APPROVED_DELEGATE_VIEW_CALL_DELTAS[path]
        for call in (
            ("UpdateConfig", "cloneContentModerationConfig"),
            ("UpdateConfig", "cloneContentModerationUserBanThresholdOverrides"),
            ("UpdateConfig", "s.reconcileDeletedContentModerationGroups"),
            ("persistContentModerationLog", "effectiveContentModerationConfigForUser"),
            ("sendCyberPolicyEmail", "contentModerationEmailVariables"),
            ("validateConfig", "validateContentModerationUserBanThresholdOverrides"),
        ):
            self.assertEqual(approved_calls.count(call), 1)

        approved_control = validator.APPROVED_DELEGATE_VIEW_CONTROL[path]
        self.assertIn(
            ("RecordCyberPolicyEvent", "if err := s.sendCyberPolicyEmail(ctx, cfg, log); err != nil {"),
            approved_control,
        )
        self.assertIn(
            ("UpdateConfig", "if input.UserBanThresholds != nil {"),
            approved_control,
        )
        self.assertIn(
            (
                "UpdateConfig",
                "if err := s.reconcileDeletedContentModerationGroups(ctx, persistedCfg, cfg); err != nil {",
            ),
            approved_control,
        )
        self.assertIn(
            (
                "validateConfig",
                "if err := validateContentModerationUserBanThresholdOverrides(cfg.UserBanThresholds); err != nil {",
            ),
            approved_control,
        )

        email_path = "backend/internal/service/content_moderation_email.go"
        self.assertIn(
            ("buildCyberPolicyNoticeEmailBody", "if cfg != nil && cfg.BanThreshold > 0 {"),
            validator.APPROVED_DELEGATE_VIEW_CONTROL[email_path],
        )


class V0219ProjectionBridgeTests(unittest.TestCase):
    def test_reviewed_calls_reject_extra_count_and_wrong_owner(self) -> None:
        cases = (
            ("backend/internal/handler/admin/subscription_handler.go", "ResetQuota", "executeAdminIdempotentJSONWithResponse"),
            ("backend/internal/handler/admin/subscription_handler.go", "ResetQuota", "adminSubscriptionResponse"),
            ("backend/internal/handler/gemini_v1beta_handler.go", "GeminiV1BetaListModels", "filterAndWriteModels"),
        )
        for path, owner, callee in cases:
            with self.subTest(path=path, callee=callee):
                row = validator.ContractRow(path, "delegate", True, 0, 0, ())
                approved = validator.BASELINE_DELEGATE_VIEW_CALL_DELTAS[(validator._v0219_vendor_commit, path)]
                count = approved.count((owner, callee))
                self.assertGreater(count, 0)
                baseline = f"func {owner}() {{\n}}\nfunc Other() {{\n}}\n"
                def check(target_owner: str, calls: int) -> None:
                    content = baseline.replace(
                        f"func {target_owner}() {{\n}}",
                        f"func {target_owner}() {{\n" + (f"    {callee}()\n" * calls) + "}",
                    )
                    validator.validate_delegate_view_structure(
                        row, "trusted-custom", baseline, content,
                        set(range(1, len(content.splitlines()) + 1)),
                        custom_baseline=True,
                        upgrade_baseline_commit=validator._v0219_vendor_commit,
                    )
                check(owner, count)
                with self.assertRaisesRegex(validator.ContractError, "unapproved executable call"):
                    check(owner, count + 1)
                with self.assertRaisesRegex(validator.ContractError, "unapproved executable call"):
                    check("Other", 1)


if __name__ == "__main__":
    unittest.main()
