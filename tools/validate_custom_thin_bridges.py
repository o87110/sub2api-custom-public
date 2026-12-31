#!/usr/bin/env python3
"""Validate the exact structural contract for official thin bridges."""

from __future__ import annotations

import argparse
import csv
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from functools import lru_cache

from upgrade_git_index import blobs, tree


CONTRACT_HEADER = [
    "path",
    "kind",
    "shadow_required",
    "approved_additions",
    "approved_deletions",
    "baseline_budget_overrides",
]
ALLOWED_KINDS = {"delegate", "view", "dto", "wire", "persistence", "compat-test"}
CUSTOM_IMPORT_RE = re.compile(r"(?:internal/custom/|@/custom/)")
CONTROL_FLOW_RE = re.compile(
    r"^\s*(?:for\s*(?:\(|\w+\s*:?=|\w+\s+(?:in|of)\b)|while\s*\(|"
    r"watch(?:Effect)?\s*\()|\.forEach\s*\(",
    re.MULTILINE,
)
ORCHESTRATION_RE = re.compile(
    r"\b(?:orchestrat|coordinat|workflow|pipeline|fallback|retry)\w*\s*\(",
    re.IGNORECASE,
)
CALL_SURFACE_PATTERNS = (
    re.compile(
        r"(?<![\w$])(?P<callee>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)"
        r"\s*(?:\?\.)?\s*\("
    ),
    re.compile(
        r"\(\s*(?P<callee>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)"
        r"\s*\)\s*(?:\?\.)?\s*\("
    ),
)
COMPUTED_CALL_SURFACE_RE = re.compile(
    r"(?:(?P<object>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*)?"
    r"(?:\?\.)?\[\s*(?P<key>[^\]\r\n]+?)\s*\]\s*\)*\s*(?:\?\.)?\s*\("
)
COMPUTED_CALL_FALLBACK_RE = re.compile(r"\]\s*\)*\s*(?:\?\.)?\s*\(")
VUE_EVENT_BINDING_RE = re.compile(
    r"(?P<binding>"
    r"@(?:\[[^\]\r\n]+\]|[A-Za-z_][\w:-]*)(?:\.[A-Za-z_][\w-]*)*"
    r"|v-on:(?:\[[^\]\r\n]+\]|[A-Za-z_][\w:-]*)(?:\.[A-Za-z_][\w-]*)*"
    r")\s*=\s*(?P<quote>[\"'])(?P<expression>.*?)(?P=quote)",
    re.DOTALL,
)
CALL_SURFACE_IGNORED = frozenset({
    "async", "await", "catch", "delete", "for", "func", "function", "if", "len",
    "make", "new", "return", "switch", "typeof", "while",
})
DELEGATE_VIEW_CONTROL_FLOW_RE = re.compile(
    r"^\s*(?:}\s*)?(?:else\s+)?(?:if\b|switch\b|select\b|for\b|while\b|"
    r"do\b|try\b|catch\b)|\bv-(?:if|else-if|for)\s*=",
    re.IGNORECASE,
)
DTO_WIRE_CONTROL_FLOW_RE = re.compile(r"^\s*(?:if\s*[\s(]|switch\s*[\s(])", re.MULTILINE)
BUSINESS_HELPER_RE = re.compile(
    r"(?:^|\s)(?:func(?:\s*\([^)]*\))?\s+|function\s+|const\s+)"
    r"(?:select|resolve|validate|calculate|fallback|retry|fee|balance|channel|payment|eligib|rate)\w*",
    re.IGNORECASE,
)

HIGH_RISK_DEFINITIONS: dict[str, tuple[re.Pattern[str], ...]] = {
    "backend/internal/service/payment_config_limits.go": tuple(
        re.compile(rf"\bfunc\s+(?:\([^)]*\)\s*)?{name}\s*\(")
        for name in (
            "pcPaymentChannelInstances",
            "pcInstancePaymentChannelLimits",
            "pcInstancePaymentTypes",
            "pcInstanceSupportsPaymentType",
        )
    ),
    "backend/internal/service/billing_cache_service.go": tuple(
        re.compile(rf"\bfunc\s+(?:\([^)]*\)\s*)?{name}\s*\(")
        for name in ("minimumBalanceGroupsForRequest", "checkGroupMinimumBalanceEligibility")
    ),
    "frontend/src/views/user/PaymentView.vue": tuple(
        re.compile(rf"\bfunction\s+{name}\s*\(")
        for name in (
            "amountFitsChannel",
            "balancePrincipalAmountForGatewayLimit",
            "attemptMobileQrFallback",
            "appendBackupChannelHint",
        )
    ),
    "frontend/src/components/admin/monitor/MonitorFormDialog.vue": (
        re.compile(r"\bfunction\s+normalizedGroupRateOverride\s*\("),
        re.compile(r"\bfunction\s+validateGroupRateDisplayTemplate\s*\("),
    ),
    "frontend/src/views/admin/GroupsView.vue": (
        re.compile(r"v-model\.number=[\"'](?:createForm|editForm)\.minimum_balance[\"']"),
        re.compile(r"Number\((?:createForm|editForm)\.minimum_balance\)"),
    ),
}

# New functions in official delegate/view bridges are denied by default. The
# names below are the reviewed persistence, DTO, or one-call adapter functions
# required by the current Custom boundary.
APPROVED_NEW_BRIDGE_FUNCTIONS: dict[str, frozenset[str]] = {
    "backend/internal/handler/admin/subscription_handler.go": frozenset({
        "BulkResetQuota",
        "ListBulkResetQuotaCandidates",
        "ProvideSubscriptionHandler",
        "UpdateCurrentCycleBulkResetEligibility",
    }),
    "backend/internal/handler/channel_monitor_user_handler.go": frozenset({"SetGroupRateResolver"}),
    "backend/internal/payment/load_balancer.go": frozenset({
        "RevalidateSelection",
        "instanceCoordinator",
        "paymentSelectionFromCustom",
        "customSelectionFromPayment",
        "SelectInstanceForNetwork",
        "LoadEnabledInstances",
        "LoadInstance",
        "LoadDailyUsage",
        "paymentInstanceRecord",
    }),
    "backend/internal/payment/provider/easypay.go": frozenset({"createBepusdtPayment", "CancelPayment"}),
    "backend/internal/service/admin_group.go": frozenset({"checkGroupMinimumBalanceForUser"}),
    "backend/internal/service/api_key_service.go": frozenset({
        "GetAvailableGroupOptions",
        "availableGroupsForUser",
    }),
    "backend/internal/service/billing_cache_service.go": frozenset({
        "LoadMinimumBalanceGroup",
        "LoadCurrentBalance",
        "checkCustomMinimumBalanceEligibility",
        "minimumBalanceGroupSnapshot",
    }),
    "backend/internal/service/channel_monitor_service.go": frozenset({
        "cloneFloat64Pointer",
        "validateGroupRateOverride",
        "validateGroupRateDisplayTemplate",
        "normalizeGroupRateDisplayTemplate",
    }),
    "backend/internal/service/payment_config_limits.go": frozenset({
        "GetAvailableMethodOptions",
        "ValidateMethodProviderCurrencyConsistency",
        "HasConfiguredProviderPaymentType",
        "pcPaymentProviderRecords",
    }),
    "backend/internal/service/payment_config_providers.go": frozenset({"validateEasyPayNativeInstance"}),
    "backend/internal/service/payment_config_service.go": frozenset({"setPaymentConfigValue"}),
    "backend/internal/service/payment_order.go": frozenset({
        "customOrderPreparationRequest",
        "HasConfiguredSelection",
        "LoadMethodCurrency",
        "CalculatePayAmount",
        "SelectOrderInstance",
        "RevalidateOrderInstance",
        "ValidatePayAmountCurrency",
        "UsesOfficialWeChatVisibleMethod",
        "LoadWeChatOAuthAppID",
        "BuildWeChatOAuth",
        "customOrderSelection",
        "paymentSelectionFromOrder",
        "buildOrderOAuthResponse",
    }),
    "backend/internal/service/payment_resume_service.go": frozenset({
        "RevalidateSelection",
        "CreateWeChatPaymentOAuthToken",
        "ParseWeChatPaymentOAuthToken",
        "SelectInstanceForNetwork",
    }),
    "backend/internal/service/subscription_service.go": frozenset({
        "AdjustSubscriptionForRefund",
        "AdminResetQuotaIfBulkEligible",
        "AdminResetQuotaIdempotent",
        "FinalizeSubscriptionRefundDeduction",
        "InvalidateSubscriptionCachesAfterCycleMutation",
        "RestoreSubscriptionTermAfterRefund",
        "invalidateAdjustedSubscriptionCache",
    }),
    "frontend/src/components/payment/PaymentProviderDialog.vue": frozenset({"setEasyPayProtocol"}),
    "frontend/src/components/payment/SubscriptionPlanCard.vue": frozenset({"handleSelect"}),
    "frontend/src/components/common/DataTable.vue": frozenset({"isRowSelectable"}),
    "frontend/src/views/admin/orders/PlanEditDialog.vue": frozenset({
        "handleRemainingQuantityInput",
        "handleRenewalEnabled",
        "renewalGraceDaysError",
        "remainingQuantityError",
        "togglePlanForSale",
    }),
    "frontend/src/views/admin/SubscriptionsView.vue": frozenset({"cancelResetQuota"}),
    "frontend/src/views/admin/affiliates/AdminAffiliateRecordsTable.vue": frozenset({
        "clearSelection",
        "handleReversalCompleted",
        "handleSelectionChange",
        "isRecordSelectable",
        "rebateSelectionLabel",
        "refreshRecords",
        "selectedRebateRecords",
    }),
    "frontend/src/views/user/KeysView.vue": frozenset({
        "refreshApiKeys",
        "handleTableSelectionChange",
        "handleBulkCompleted",
    }),
    "frontend/src/views/user/PaymentView.vue": frozenset({
        "beginOrder",
        "cancelBepusdtNetworkSelection",
        "confirmBepusdtNetworkSelection",
        "isBepusdtNativeChannel",
    }),
}


def _approved_call_deltas(
    *groups: tuple[str, dict[str, int]],
) -> tuple[tuple[str, str], ...]:
    result: list[tuple[str, str]] = []
    for function_name, calls in groups:
        for callee, count in calls.items():
            result.extend((function_name, callee) for _ in range(count))
    return tuple(result)


# Positive call-surface deltas are exact per path, owning function, callee and
# count. Updating a ledger Blob or line budget cannot authorize an additional
# delegate/view operation without an explicit structural review here.
APPROVED_DELEGATE_VIEW_CALL_DELTAS: dict[str, tuple[tuple[str, str], ...]] = {
    'backend/internal/handler/admin/subscription_handler.go': _approved_call_deltas(
        ('<top-level>', {
            'AdminResetQuota': 1,
            'AdminResetQuotaIdempotent': 1,
            'const': 1,
        }),
        ('BulkResetQuota', {
            'adminActorScope': 1,
            'c.GetHeader': 1,
            'c.ShouldBindJSON': 1,
            'claimedAt.Add': 1,
            'err.Error': 1,
            'executeAdminIdempotentJSON': 1,
            'h.bulkResetService.ResetSelected': 1,
            'idempotencyexecution.FromContext': 1,
            'idempotencyexecution.New': 1,
            'response.BadRequest': 4,
            'response.ErrorFrom': 2,
            'service.DefaultWriteIdempotencyTTL': 1,
            'service.HashIdempotencyKey': 1,
            'service.NormalizeIdempotencyKey': 1,
            'strconv.Itoa': 1,
            'time.Now': 1,
        }),
        ('ListBulkResetQuotaCandidates', {
            'c.Request.Context': 1,
            'h.bulkResetService.ListCandidates': 1,
            'response.ErrorFrom': 1,
            'response.Success': 1,
        }),
        ('ResetQuota', {
            'adminActorScope': 1,
            'c.GetHeader': 1,
            'claimedAt.Add': 1,
            'dto.UserSubscriptionFromServiceAdmin': 1,
            'executeAdminIdempotentJSON': 1,
            'idempotencyexecution.FromContext': 1,
            'idempotencyexecution.New': 1,
            'resetter.AdminResetQuota': 1,
            'resetter.AdminResetQuotaIdempotent': 1,
            'response.ErrorFrom': 2,
            'service.DefaultWriteIdempotencyTTL': 1,
            'service.HashIdempotencyKey': 1,
            'service.NormalizeIdempotencyKey': 1,
            'time.Now': 1,
        }),
        ('UpdateCurrentCycleBulkResetEligibility', {
            'c.Param': 1,
            'c.Request.Context': 2,
            'c.ShouldBindJSON': 1,
            'dto.UserSubscriptionFromServiceAdmin': 1,
            'err.Error': 1,
            'h.bulkResetService.UpdateCurrentCycleManualEligibility': 1,
            'h.subscriptionService.GetByID': 1,
            'response.BadRequest': 2,
            'response.ErrorFrom': 2,
            'response.Success': 1,
            'strconv.ParseInt': 1,
        }),
    ),
    'backend/internal/handler/admin/setting_handler.go': _approved_call_deltas(
        ('GetSettings', {'response.ErrorFrom': 1}),
    ),
    'backend/internal/service/idempotency.go': _approved_call_deltas(
        ('Execute', {
            'Add': 1,
            'c.renewProcessingLease': 1,
            'cancel': 2,
            'context.WithTimeout': 2,
            'context.WithoutCancel': 2,
            'idempotencyexecution.New': 1,
            'idempotencyexecution.WithContext': 1,
            'stopRenewal': 1,
            'time.Now': 1,
        }),
    ),
    'backend/internal/handler/admin/setting_handler_update.go': _approved_call_deltas(
        ('UpdateSettings', {'boolValueOrDefault': 1, 'response.ErrorFrom': 1}),
    ),
    'backend/internal/handler/admin/system_handler.go': _approved_call_deltas(
        ('Rollback', {'response.Error': 1}),
    ),
    'backend/internal/handler/api_key_handler.go': _approved_call_deltas(
        ('GetAvailableGroups', {'h.apiKeyService.GetAvailableGroupOptions': 1}),
    ),
    'backend/internal/handler/auth_wechat_oauth.go': _approved_call_deltas(
        ('WeChatPaymentOAuthCallback', {'redirectOAuthError': 1, 'strings.ToLower': 1, 'strings.TrimSpace': 1}),
        ('WeChatPaymentOAuthStart', {'ParseWeChatPaymentOAuthToken': 1, 'c.Query': 2, 'h.wechatPaymentResumeService': 1, 'response.BadRequest': 1, 'response.ErrorFrom': 1, 'strings.ToLower': 1, 'strings.TrimSpace': 2}),
    ),
    'backend/internal/handler/channel_monitor_user_handler.go': _approved_call_deltas(
        ('<top-level>', {'Resolve': 1}),
        ('List', {'c.Request.Context': 1, 'h.groupRateResolver.Resolve': 1}),
    ),
    'backend/internal/handler/gateway_handler.go': _approved_call_deltas(
        ('billingErrorDetails', {'pkgerrors.Message': 1, 'pkgerrors.Reason': 1}),
    ),
    'backend/internal/handler/openai_gateway_handler.go': _approved_call_deltas(
        ('recordCyberPolicyIfMarked', {'c.Request.Context': 1, 'cmSvc.CyberPolicyGroupInScope': 1}),
        ('rejectIfCyberSessionBlocked', {'c.Request.Context': 1, 'h.contentModerationService.CyberPolicyGroupInScope': 1}),
    ),
    'backend/internal/server/routes/admin.go': _approved_call_deltas(
        ('registerAffiliateRoutes', {
            'affiliates.POST': 2,
        }),
        ('registerSubscriptionRoutes', {
            'subscriptions.GET': 1,
            'subscriptions.POST': 1,
            'subscriptions.PUT': 1,
        }),
    ),
    'backend/internal/handler/payment_handler.go': _approved_call_deltas(
        ('GetCheckoutInfo', {
            'h.configService.GetAvailableMethodOptions': 1,
            'h.paymentService.ListPlansForUser': 1,
            'middleware2.GetAuthSubjectFromContext': 1,
            'response.ErrorFrom': 2,
            'subscriptioninventory.IsSoldOut': 1,
        }),
        ('GetPlans', {
            'h.paymentService.ListPlansForUser': 1,
            'middleware2.GetAuthSubjectFromContext': 1,
            'subscriptioninventory.IsSoldOut': 1,
        }),
        ('applyWeChatPaymentResumeClaims', {'infraerrors.BadRequest': 3, 'math.IsInf': 1, 'math.IsNaN': 1, 'paymentchannels.IsValidSelection': 1, 'strings.EqualFold': 1, 'strings.ToLower': 1, 'strings.TrimSpace': 2}),
    ),
    'backend/internal/handler/payment_webhook_handler.go': _approved_call_deltas(
        ('extractOutTradeNo', {
            'byte': 1,
            'json.Unmarshal': 1,
            'strings.TrimSpace': 1,
        }),
        ('handleNotify', {
            'c.String': 2,
            'strings.HasPrefix': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'frontend/src/components/common/DataTable.vue': _approved_call_deltas(
        ('<top-level>', {
            'filter': 1,
            'isRowSelectable': 3,
            'map': 1,
            'props.rowSelectable': 1,
        }),
        ('toggleRowSelection', {
            'isRowSelectable': 1,
        }),
    ),
    'frontend/src/views/admin/affiliates/AdminAffiliateRecordsTable.vue': _approved_call_deltas(
        ('<top-level>', {
            'formatAmount': 3,
            'formatDateTime': 1,
            't': 9,
        }),
        ('reloadFromFirstPage', {'clearSelection': 1}),
        ('refreshRecords', {'clearSelection': 1, 'loadRecords': 1}),
        ('handlePageChange', {'clearSelection': 1}),
        ('handlePageSizeChange', {'clearSelection': 1}),
        ('handleSort', {'clearSelection': 1}),
        ('selectedRebateRecords', {
            'Set': 1,
            'computed': 1,
            'filter': 1,
            'selected.has': 1,
        }),
        ('rebateSelectionLabel', {'t': 1}),
        ('handleSelectionChange', {
            'Number': 1,
            'Number.isInteger': 1,
            'filter': 1,
            'map': 1,
            'slice': 1,
        }),
        ('handleReversalCompleted', {
            'appStore.showSuccess': 1,
            'clearSelection': 1,
            'formatAmount': 1,
            'loadRecords': 1,
            't': 1,
        }),
        ('<template:@change>', {'reloadFromFirstPage': 1}),
        ('<template:@click>', {'refreshRecords': 1}),
        ('<template:@clear>', {'clearSelection': 1}),
        ('<template:@completed>', {'handleReversalCompleted': 1}),
        ('<template:@update:selected-keys>', {'handleSelectionChange': 1}),
    ),
    'backend/internal/payment/load_balancer.go': _approved_call_deltas(
		('<top-level>', {'RevalidateSelection': 1}),
		('<top-level>', {'SelectInstanceForNetwork': 1}),
        ('LoadDailyUsage', {'Aggregate': 1, 'GroupBy': 1, 'Scan': 1, 'Where': 1, 'dbent.Sum': 1, 'lb.db.PaymentOrder.Query': 1, 'paymentorder.CreatedAtGTE': 1, 'paymentorder.ProviderInstanceIDIn': 1, 'paymentorder.StatusIn': 1, 'startOfDay': 1, 'time.Now': 1}),
        ('LoadEnabledInstances', {'All': 1, 'Where': 1, 'append': 1, 'dbent.Asc': 1, 'fmt.Errorf': 1, 'lb.db.PaymentProviderInstance.Query': 1, 'lb.paymentInstanceRecord': 1, 'paymentproviderinstance.Enabled': 1, 'paymentproviderinstance.ProviderKey': 1, 'query.Order': 1, 'query.Where': 1}),
        ('LoadInstance', {'dbent.IsNotFound': 1, 'fmt.Errorf': 1, 'lb.db.PaymentProviderInstance.Get': 1, 'lb.paymentInstanceRecord': 1}),
        ('NewDefaultLoadBalancer', {'paymentchannels.NewInstanceCoordinator': 1}),
        ('RevalidateSelection', {'Revalidate': 1, 'customSelectionFromPayment': 1, 'lb.instanceCoordinator': 1}),
		('SelectInstance', {'Select': 1, 'lb.instanceCoordinator': 1, 'paymentSelectionFromCustom': 1, 'slog.Info': 1, 'string': 1, 'wxpayJSAPIAppIDFromContext': 1}),
		('SelectInstanceForNetwork', {'Select': 1, 'lb.instanceCoordinator': 1, 'paymentSelectionFromCustom': 1, 'slog.Info': 1, 'slog.Warn': 1, 'string': 1, 'wxpayJSAPIAppIDFromContext': 1}),
        ('instanceCoordinator', {'lb.coordinatorOnce.Do': 1, 'paymentchannels.NewInstanceCoordinator': 1}),
        ('paymentInstanceRecord', {'fmt.Errorf': 1, 'lb.decryptConfig': 1}),
    ),
    'backend/internal/payment/provider/easypay.go': _approved_call_deltas(
        ('resolveCID', {'paymentchannels.ResolveEasyPayCID': 1}),
        ('NewEasyPay', {'fmt.Errorf': 3, 'paymentchannels.NormalizeEasyPayProtocol': 1, 'paymentchannels.ParseBepusdtNetworks': 1, 'strings.TrimSpace': 3}),
        ('SupportedTypes', {'paymentchannels.IsBepusdtNativeConfig': 1}),
        ('CreatePayment', {'paymentchannels.IsBepusdtNativeConfig': 1, 'e.createBepusdtPayment': 1}),
        ('createBepusdtPayment', {'paymentchannels.ValidateBepusdtPaymentNetwork': 1, 'strconv.ParseFloat': 1, 'strings.TrimSpace': 1, 'paymentchannels.NewBepusdtClient': 1, 'e.apiBase': 1, 'paymentchannels.BepusdtNetworkByCode': 1, 'client.CreateTransaction': 1, 'e.resolveURLs': 1, 'fmt.Errorf': 2}),
        ('QueryOrder', {'paymentchannels.IsBepusdtNativeConfig': 1, 'paymentchannels.NewBepusdtClient': 1, 'e.apiBase': 1, 'client.Info': 1, 'fmt.Errorf': 2}),
        ('VerifyNotification', {'paymentchannels.IsBepusdtNativeConfig': 1, 'paymentchannels.ParseBepusdtNotification': 1}),
        ('Refund', {'paymentchannels.IsBepusdtNativeConfig': 1, 'fmt.Errorf': 1}),
        ('CancelPayment', {'paymentchannels.IsBepusdtNativeConfig': 1, 'paymentchannels.NewBepusdtClient': 1, 'e.apiBase': 1, 'client.Cancel': 1}),
    ),
    'backend/internal/service/admin_group.go': _approved_call_deltas(
        ('AdminUpdateAPIKeyGroupID', {'fmt.Errorf': 1, 's.apiKeyRepo.Update': 1, 's.authCacheInvalidator.InvalidateAuthCacheByKey': 1, 's.checkGroupMinimumBalanceForUser': 1}),
        ('CreateGroup', {'infraerrors.BadRequest': 1, 'math.IsInf': 1, 'math.IsNaN': 1}),
        ('ReplaceUserGroup', {'s.checkGroupMinimumBalanceForUser': 1}),
        ('UpdateGroup', {'infraerrors.BadRequest': 1, 'math.IsInf': 1, 'math.IsNaN': 1}),
        ('checkGroupMinimumBalanceForUser', {'groupaccess.CheckMinimumBalance': 1, 'infraerrors.InternalServer': 1, 's.userRepo.GetByID': 1}),
    ),
    'backend/internal/service/api_key_service.go': _approved_call_deltas(
        ('Create', {'groupaccess.CheckMinimumBalance': 1}),
        ('GetAvailableGroupOptions', {'append': 1, 'groupaccess.EvaluateMinimumBalance': 1, 's.availableGroupsForUser': 1}),
        ('GetAvailableGroups', {'s.availableGroupsForUser': 1}),
        ('Update', {'groupaccess.CheckMinimumBalance': 1}),
        ('availableGroupsForUser', {'append': 1, 'fmt.Errorf': 3, 's.canUserBindGroupInternal': 1, 's.groupRepo.ListActive': 1, 's.userRepo.GetByID': 1, 's.userSubRepo.ListActiveByUserID': 1}),
    ),
    'backend/internal/service/batch_image_public.go': _approved_call_deltas(
        ('Submit', {'ErrBillingServiceUnavailable.WithCause': 1, 'groupaccess.CheckMinimumBalance': 1, 's.UserRepo.GetByID': 1}),
    ),
    'backend/internal/service/billing_cache_service.go': _approved_call_deltas(
        ('<top-level>', {'GetGroupByIDForMinimumBalance': 1}),
        ('CheckBillingEligibility', {'s.checkCustomMinimumBalanceEligibility': 1}),
        ('LoadCurrentBalance', {'a.service.getUserBalanceFromDB': 1}),
        ('LoadMinimumBalanceGroup', {'a.loader.GetGroupByIDForMinimumBalance': 1, 'minimumBalanceGroupSnapshot': 1}),
        ('checkCustomMinimumBalanceEligibility', {'ErrBillingServiceUnavailable.WithCause': 1, 'IsClaudeCodeClient': 1, 'checker.Check': 1, 'ctx.Value': 1, 'errors.As': 1, 'errors.Is': 1, 'groupaccess.NewEligibilityChecker': 1, 'logger.LegacyPrintf': 1, 'minimumBalanceGroupSnapshot': 1}),
    ),
    'backend/internal/service/channel_monitor_service.go': _approved_call_deltas(
        ('Create', {'cloneFloat64Pointer': 1, 'normalizeGroupRateDisplayTemplate': 1}),
        ('Duplicate', {'cloneFloat64Pointer': 1}),
        ('applyMonitorUpdate', {'cloneFloat64Pointer': 1, 'normalizeGroupRateDisplayTemplate': 1, 'validateGroupRateDisplayTemplate': 1, 'validateGroupRateOverride': 1}),
        ('normalizeGroupRateDisplayTemplate', {'channelmonitorratedisplay.NormalizeTemplate': 1}),
        ('validateCreateParams', {'validateGroupRateDisplayTemplate': 1, 'validateGroupRateOverride': 1}),
        ('validateGroupRateDisplayTemplate', {'channelmonitorratedisplay.NormalizeTemplate': 1}),
        ('validateGroupRateOverride', {'channelmonitorratedisplay.ValidOverride': 1}),
    ),
    'backend/internal/service/content_moderation.go': _approved_call_deltas(
        ('Check', {
            'applyCustomContentModerationKeywordExcerpt': 1,
            'cfg.includesAPIAuditGroup': 1,
            'content.ExcerptText': 1,
            'contentModerationLogGroupID': 1,
            's.recordPreBlockSyncMetric': 1,
            'slog.Info': 1,
        }),
        ('RecordCyberPolicyEvent', {'s.tryRecordCustomCyberPolicyEvent': 1}),
        ('UpdateConfig', {
            'cloneContentModerationConfig': 1,
            'cloneContentModerationUserBanThresholdOverrides': 1,
            'infraerrors.BadRequest': 1,
            'normalizeContentModerationAPIAuditScope': 1,
            's.reconcileDeletedContentModerationGroups': 1,
            'validateContentModerationAPIAuditBanThreshold': 1,
        }),
        ('applyFlaggedAccountSideEffects', {
            'contentModerationNotificationConfigForBanEvaluation': 1,
            's.countFlaggedByUserSince': 1,
            's.evaluateContentModerationBanRules': 1,
            'slog.Warn': 1,
        }),
        ('cloneContentModerationConfig', {
            'cloneContentModerationUserBanThresholdOverrides': 1,
            'normalizeContentModerationAPIAuditScope': 1,
        }),
        ('configView', {
            'cloneContentModerationUserBanThresholdOverrides': 1,
            'normalizeContentModerationAPIAuditScope': 1,
        }),
        ('defaultContentModerationConfig', {'defaultContentModerationAPIAuditScope': 1}),
        ('normalize', {
            'cloneContentModerationUserBanThresholdOverrides': 1,
            'normalizeContentModerationAPIAuditScope': 1,
            'validateContentModerationAPIAuditBanThreshold': 1,
        }),
        ('parseContentModerationConfig', {'byte': 1, 'json.Unmarshal': 1}),
        ('persistContentModerationLog', {'effectiveContentModerationConfigForUser': 1}),
        ('sendCyberPolicyEmail', {'contentModerationEmailVariables': 1}),
        ('validateConfig', {
            'err.Error': 2,
            'fmt.Sprintf': 1,
            'infraerrors.BadRequest': 4,
            's.groupRepo.GetByIDLite': 1,
            'validateContentModerationAPIAuditScope': 1,
            'validateContentModerationAPIAuditBanThreshold': 1,
            'validateContentModerationUserBanThresholdOverrides': 1,
        }),
        ('worker', {
            'cfg.includesAPIAuditGroup': 1,
            's.loadRuntimeSnapshot': 1,
        }),
    ),
    'backend/internal/service/payment_config_limits.go': _approved_call_deltas(
        ('GetAvailableMethodOptions', {'All': 1, 'BuildOptions': 1, 'Where': 1, 'fmt.Errorf': 1, 'paymentproviderinstance.EnabledEQ': 1, 's.entClient.PaymentProviderInstance.Query': 1, 's.pcPaymentProviderRecords': 1}),
        ('HasConfiguredProviderPaymentType', {'All': 1, 'HasConfiguredSelection': 1, 'NormalizeVisibleMethod': 1, 'fmt.Errorf': 1, 's.entClient.PaymentProviderInstance.Query': 1, 's.pcPaymentProviderRecords': 1, 'strings.ToLower': 1, 'strings.TrimSpace': 1}),
        ('ValidateMethodProviderCurrencyConsistency', {'All': 1, 'NormalizeVisibleMethod': 1, 'ValidateCurrency': 1, 'Where': 1, 'WithMetadata': 1, 'fmt.Errorf': 1, 'infraerrors.ServiceUnavailable': 1, 'paymentproviderinstance.EnabledEQ': 1, 's.ValidateMethodCurrencyConsistency': 1, 's.entClient.PaymentProviderInstance.Query': 1, 's.pcPaymentProviderRecords': 1, 'strings.ToLower': 1, 'strings.TrimSpace': 1}),
        ('pcPaymentProviderRecords', {'append': 1, 'int64': 1, 'paymentProviderConfigCurrency': 1, 's.decryptConfig': 1}),
        ('pcAggregateMethodDisplayName', {'append': 1, 'paymentchannels.AggregateDisplayName': 1}),
    ),
    'backend/internal/service/payment_config_providers.go': _approved_call_deltas(
        ('validateEasyPayCustomMethods', {'infraerrors.BadRequest': 3, 'paymentchannels.ClassifyEasyPayCustomType': 1, 'paymentchannels.NormalizeEasyPayProtocol': 1, 'strings.EqualFold': 1, 'strings.TrimSpace': 1, 'err.Error': 1}),
        ('CreateProviderInstance', {'validateEasyPayNativeInstance': 1}),
        ('UpdateProviderInstance', {'validateEasyPayNativeInstance': 1}),
        ('validateEasyPayNativeInstance', {'paymentchannels.ValidateBepusdtProviderMode': 1, 'infraerrors.BadRequest': 1, 'err.Error': 1}),
    ),
    'backend/internal/service/payment_config_plans.go': _approved_call_deltas(
        ('CreatePlan', {'SetAllowBulkQuotaReset': 1, 'SetAllowExistingUserRenewal': 1, 'SetNillableRemainingQuantity': 1, 'SetRenewalGraceDays': 1, 'SetSoldOutAction': 1, 'subscriptioninventory.NormalizeSoldOutAction': 1, 'subscriptioninventory.ValidateConfiguredQuantity': 1, 'subscriptioninventory.ValidateRenewalGraceDays': 1}),
        ('ListPlansForSale', {'subscriptioninventory.ListPlansForSale': 1}),
        ('UpdatePlan', {'subscriptioninventory.UpdateAdminPlan': 1}),
        ('validatePlanPatch', {'subscriptioninventory.ValidateRenewalGraceDays': 1, 'subscriptioninventory.ValidateSoldOutActionPatch': 1}),
    ),
    'backend/internal/service/payment_config_service.go': _approved_call_deltas(
        ('GetPaymentConfig', {'fmt.Errorf': 1, 'paymentchannels.ParseChannelSettings': 1}),
        ('UpdatePaymentConfig', {'err.Error': 1, 'infraerrors.BadRequest': 1, 'paymentchannels.SerializeChannelSettings': 1, 'setPaymentConfigValue': 26}),
    ),
    'backend/internal/service/payment_fulfillment.go': _approved_call_deltas(
        ('applyAffiliateRebateForOrder', {
            's.affiliateService.AccrueInviteRebateForPaymentOrder': 1,
        }),
        ('ensurePaymentSubscriptionAssigned', {
            'fmt.Errorf': 1,
            'strconv.FormatInt': 1,
            'subscriptioninventory.ConsumeForFulfillment': 1,
        }),
    ),
    'backend/internal/service/payment_order.go': _approved_call_deltas(
        ('BuildWeChatOAuth', {'loader.service.buildWeChatOAuthRequiredResponse': 1}),
        ('CalculatePayAmount', {'calculateCreateOrderPayAmountForOrderType': 1}),
        ('CreateOrder', {'Prepare': 1, 'buildOrderOAuthResponse': 1, 'customOrderPreparationRequest': 1, 'paymentSelectionFromOrder': 1, 'paymentchannels.NewOrderCoordinator': 1, 'slog.Error': 1, 'subscriptioninventory.TransitionPendingOrderAndRelease': 1, 'infraerrors.BadRequest': 1, 'strings.ToLower': 1, 'strings.TrimSpace': 1}),
        ('HasConfiguredSelection', {'loader.service.configService.HasConfiguredProviderPaymentType': 1}),
        ('LoadMethodCurrency', {'loader.service.configService.ValidateMethodProviderCurrencyConsistency': 1}),
        ('LoadWeChatOAuthAppID', {'loader.service.getWeChatPaymentOAuthCredential': 1}),
        ('RevalidateOrderInstance', {'loader.service.loadBalancer.RevalidateSelection': 1, 'paymentSelectionFromOrder': 1}),
        ('SelectOrderInstance', {'customOrderSelection': 1, 'loader.service.loadBalancer.SelectInstance': 2, 'networkAware.SelectInstanceForNetwork': 1, 'payment.Strategy': 1, 'payment.WithWxpayJSAPIAppID': 1, 'strings.TrimSpace': 1}),
        ('UsesOfficialWeChatVisibleMethod', {'loader.service.usesOfficialWxpayVisibleMethod': 1}),
        ('ValidatePayAmountCurrency', {'paymentSelectionFromOrder': 1, 'validateSelectedCreateOrderAmountCurrency': 1}),
        ('buildWeChatOAuthRequiredResponse', {'CreateWeChatPaymentOAuthToken': 1, 'fmt.Errorf': 1, 's.paymentResume': 1, 'strconv.FormatFloat': 1}),
        ('buildWeChatPaymentOAuthStartURL', {'q.Set': 2, 'strings.TrimSpace': 2}),
        ('createOrderInTx', {'SetPlanInventoryState': 1, 'subscriptioninventory.PrepareOrderInventory': 1, 'time.Now': 1, 'tx.Client': 1}),
        ('invokeProvider', {'RevalidateBeforeProvider': 1, 'customOrderSelection': 1, 'paymentchannels.NewOrderCoordinator': 1, 'int64': 1}),
        ('buildPaymentOrderProviderSnapshot', {'paymentchannels.BepusdtNetworkByCode': 1, 'paymentchannels.NormalizeEasyPayProtocol': 1, 'strings.TrimSpace': 1}),
        ('validateSubOrder', {'subscriptioninventory.AuthorizePlanForOrder': 1, 'time.Now': 1}),
    ),
    'backend/internal/service/payment_order_lifecycle.go': _approved_call_deltas(
        ('cancelCore', {'subscriptioninventory.TransitionPendingOrderAndRelease': 1}),
    ),
    'backend/internal/service/payment_resume_service.go': _approved_call_deltas(
        ('CreateWeChatPaymentOAuthToken', {'paymentchannels.PrepareWeChatOAuthClaims': 1, 's.createSignedToken': 1, 's.ensureSigningKey': 1, 'time.Now': 1}),
        ('CreateWeChatPaymentResumeToken', {'paymentchannels.PrepareWeChatResumeClaims': 1}),
        ('ParseWeChatPaymentOAuthToken', {'err.Error': 1, 'infraerrors.BadRequest': 3, 'paymentchannels.ValidateWeChatOAuthClaims': 1, 's.ensureSigningKey': 1, 's.parseSignedToken': 1, 'validatePaymentResumeExpiry': 1}),
        ('ParseWeChatPaymentResumeToken', {'err.Error': 1, 'paymentchannels.ValidateWeChatResumeClaims': 1}),
        ('RevalidateSelection', {'lb.inner.RevalidateSelection': 1}),
        ('SelectInstanceForNetwork', {'NormalizeVisibleMethod': 1, 'fmt.Errorf': 1, 'lb.configService.resolveEnabledVisibleMethodInstance': 1, 'lb.inner.SelectInstance': 2, 'networkAware.SelectInstanceForNetwork': 2}),
    ),
    'backend/internal/service/payment_refund.go': _approved_call_deltas(
        ('ExecuteRefund', {'s.subscriptionSvc.AdjustSubscriptionForRefund': 1}),
        ('RollbackRefund', {'s.subscriptionSvc.RestoreSubscriptionTermAfterRefund': 1}),
        ('applyRefundFinalDeduction', {'s.subscriptionSvc.FinalizeSubscriptionRefundDeduction': 1}),
    ),
    'backend/internal/service/subscription_service.go': _approved_call_deltas(
        ('AdjustSubscriptionForRefund', {
            'infraerrors.InternalServer': 1,
            'repo.AdjustTerm': 1,
            's.invalidateAdjustedSubscriptionCache': 1,
            's.now': 1,
        }),
        ('AdminResetQuota', {
            'repo.ResetQuota': 1,
            's.invalidateSubscriptionCaches': 1,
            's.now': 1,
        }),
        ('AdminResetQuotaIdempotent', {
            'infraerrors.InternalServer': 1,
            'repo.ResetQuota': 1,
            's.invalidateSubscriptionCaches': 1,
            's.now': 1,
        }),
        ('AdminResetQuotaIfBulkEligible', {
            'infraerrors.InternalServer': 1,
            'repo.ResetQuotaIfBulkEligible': 1,
            's.invalidateSubscriptionCaches': 1,
            's.now': 1,
        }),
        ('InvalidateSubscriptionCachesAfterCycleMutation', {
            's.invalidateSubscriptionCaches': 1,
        }),
        ('EnsureWindowMaintenance', {'repo.EnsureWindowMaintenance': 1, 's.now': 1}),
        ('ExtendSubscription', {
            'repo.AdjustTerm': 1,
            's.invalidateAdjustedSubscriptionCache': 1,
            's.now': 1,
            's.userSubRepo.GetByIDForUpdate': 1,
            's.withSubscriptionUpdateTx': 1,
        }),
        ('FinalizeSubscriptionRefundDeduction', {
            'errors.Is': 1,
            'infraerrors.InternalServer': 1,
            'repo.AdjustTerm': 1,
            's.invalidateAdjustedSubscriptionCache': 1,
            's.now': 1,
        }),
        ('RestoreSubscriptionTermAfterRefund', {
            'infraerrors.InternalServer': 1,
            'repo.RestoreTermSnapshotExact': 1,
            's.invalidateAdjustedSubscriptionCache': 1,
        }),
        ('ValidateAndCheckLimits', {'subscriptionquota.NeedsAdvance': 1}),
        ('invalidateAdjustedSubscriptionCache', {
            'cancel': 1,
            'context.Background': 1,
            'context.WithTimeout': 1,
            's.InvalidateSubCache': 1,
            's.billingCacheService.InvalidateSubscription': 1,
        }),
        ('normalizeExpiredWindowsAt', {'subscriptionquota.NeedsAdvance': 1}),
        ('updateExistingSubscriptionTerm', {
            'repo.RenewExistingTerm': 1,
            's.now': 1,
            'time.Now': 1,
        }),
    ),
    'frontend/src/components/admin/monitor/MonitorFormDialog.vue': _approved_call_deltas(
        ('<top-level>', {'createEmptyMonitorGroupRateFormState': 1, 'ref': 1, 't': 1}),
        ('buildPayload', {'buildMonitorGroupRateCreateFields': 1}),
        ('handleSubmit', {'appStore.showError': 1, 'buildMonitorGroupRateUpdateFields': 1, 't': 1, 'validateMonitorGroupRateForm': 1}),
        ('loadFromMonitor', {'monitorGroupRateFormStateFromSource': 1}),
        ('resetForm', {'createEmptyMonitorGroupRateFormState': 1}),
    ),
    'frontend/src/components/payment/AmountInput.vue': _approved_call_deltas(
        ('<top-level>', {'RegExp': 1, 'computed': 3, 'currencySymbol': 1, 'normalizePaymentCurrency': 1, 'paymentCurrencyFractionDigits': 1}),
        ('handleInput', {'amountPattern.value.test': 1}),
    ),
    'frontend/src/components/payment/PaymentProviderDialog.vue': _approved_call_deltas(
        ('<top-level>', {'t': 1}),
        ('validateEasyPayCustomMethods', {'classifyEasyPayCustomType': 1}),
    ),
    'frontend/src/components/payment/SubscriptionPlanCard.vue': _approved_call_deltas(
        ('<template:@click>', {'handleSelect': 1}),
        ('<top-level>', {'computed': 2, 'isPlanPurchasable': 1, 'isPlanSoldOut': 1, 't': 2}),
        ('handleSelect', {'emit': 1}),
    ),
    'frontend/src/components/payment/paymentFlow.ts': _approved_call_deltas(
        ('buildCreateOrderPayload', {'input.providerKey.trim': 1, 'input.paymentNetwork.trim': 1, 'toLowerCase': 2, 'trim': 2}),
        ('decidePaymentLaunch', {'toLowerCase': 2, 'trim': 2}),
    ),
    'frontend/src/components/user/monitor/MonitorCard.vue': _approved_call_deltas(
        ('<top-level>', {'statusLabel': 1}),
    ),
    'frontend/src/features/channel-monitor-v2/RelayPulseMatrix.vue': _approved_call_deltas(
        ('<top-level>', {'computed': 1, 'matrixWheelZoomHint': 1}),
        ('onMatrixWheel', {'resolveMatrixWheelZoomTrack': 1}),
    ),
    'frontend/src/views/admin/GroupsView.vue': _approved_call_deltas(
        ('<top-level>', {'minimumBalanceFormValue': 2, 'ref': 2}),
        ('closeCreateModal', {'minimumBalanceFormValue': 1}),
        ('closeEditModal', {'minimumBalanceFormValue': 1}),
        ('handleCreateGroup', {'appStore.showError': 1, 'normalizeMinimumBalanceFormValue': 1, 't': 1}),
        ('handleEdit', {'minimumBalanceFormValue': 1}),
        ('handleUpdateGroup', {'appStore.showError': 1, 'normalizeMinimumBalanceFormValue': 1, 't': 1}),
    ),
    'frontend/src/views/admin/orders/AdminPaymentPlansView.vue': _approved_call_deltas(
        ('<top-level>', {'canListSoldOutPlan': 3, 'isPlanSoldOut': 3, 't': 4}),
        ('toggleForSale', {'appStore.showError': 1, 'canListSoldOutPlan': 1, 'isPlanSoldOut': 1, 't': 1}),
    ),
    'frontend/src/views/admin/orders/PlanEditDialog.vue': _approved_call_deltas(
        ('<template:@click>', {'togglePlanForSale': 1}),
        ('<template:@update:model-value>', {'handleRemainingQuantityInput': 1}),
        ('<template:@update:enabled>', {'handleRenewalEnabled': 1}),
        ('<template:@update:grace-days>', {'planForm.renewal_grace_days = $event': 1}),
        ('<top-level>', {'String': 1, 'computed': 1, 'ref': 5, 'remainingQuantityInput.value.trim': 1}),
        ('buildPlanPayload', {'inventoryQuantityValue': 2}),
        ('handleSavePlan', {'appStore.showError': 2}),
        ('remainingQuantityError', {'computed': 1, 'isInventoryQuantity': 1, 'remainingQuantityInput.value.trim': 1, 't': 1}),
        ('renewalGraceDaysError', {'Number.isInteger': 1, 't': 1, 'computed': 1}),
        ('togglePlanForSale', {'appStore.showError': 1, 'remainingQuantityInput.value.trim': 1, 't': 1}),
    ),
    'frontend/src/views/admin/SettingsView.vue': _approved_call_deltas(
        ('<top-level>', {'Number': 1}),
        ('saveSettings', {'appStore.showError': 1, 'localText': 1, 'paymentChannelSettingsRef.value.validate': 1}),
    ),
    'frontend/src/views/admin/SubscriptionsView.vue': _approved_call_deltas(
        ('<template:@cancel>', {'cancelResetQuota': 1}),
        ('<template:@click>', {'showBulkResetDialog = true': 1}),
        ('<template:@close>', {'showBulkResetDialog = false': 1}),
        ('<template:@completed>', {'loadSubscriptions': 1}),
        ('<template:@updated>', {'loadSubscriptions': 1}),
        ('<template:@change>', {'resetAssignUsers': 1}),
        ('<template:@click>', {'clearSelection': 1}),
        ('<template:@close>', {'bulkAction = null': 1}),
        ('<template:@completed>', {'handleBulkCompleted': 1}),
        ('<template:@update:selected-keys>', {'handleSelectedKeysUpdate': 1}),
        ('<top-level>', {'assignUsers.filter': 1, 'assignUsers.some': 1, 'openBulkAction': 1, 'ref': 1, 't': 12}),
        ('applyFilters', {'clearSelection': 1}),
        ('debounceSearchUsers', {'userSearchKeyword.value.trim': 1}),
        ('handleAssignSubscription', {
            'Number.isInteger': 1,
            'Set': 1,
            'adminAPI.subscriptions.bulkAssign': 1,
            'appStore.showSuccess': 1,
            'assignUsers.value.filter': 1,
            'assignUsers.value.map': 1,
            'loadSubscriptions': 1,
            'result.subscriptions.map': 1,
            'successIds.has': 1,
            't': 1,
        }),
        ('handlePageChange', {'clearSelection': 1}),
        ('handlePageSizeChange', {'clearSelection': 1}),
        ('handleSelectedKeysUpdate', {
            'Set': 1,
            'keys.filter': 1,
            'setSelectedIds': 1,
            'subscriptions.value.map': 1,
            'visibleIds.has': 1,
        }),
        ('handleSort', {'clearSelection': 1}),
        ('loadSubscriptions', {
            'Set': 1,
            'response.items.map': 1,
            'selectedIds.value.filter': 1,
            'setSelectedIds': 1,
            'visibleIds.has': 1,
        }),
        ('searchUsers', {'adminAPI.users.list': 1}),
        ('selectUser', {'assignUsers.value.some': 1}),
        ('handleResetQuota', {'Date.now': 1, 'Math.random': 1, 'randomUUID': 1}),
    ),
    'frontend/src/views/user/KeysView.vue': _approved_call_deltas(
        ('<top-level>', {
            'KEY_GROUP_PROVIDERS.map': 1,
            'apiKeys.value.filter': 1,
            'balanceRequirementForGroup': 2,
            'balanceRequirementsByGroupID.value.get': 1,
            'computed': 3,
            'customApiKeyBulkText': 1,
            'formGroupOptions.value.some': 1,
            'getKeyGroupProvider': 2,
            'groupBalanceRequirement': 1,
            'groupBalanceRequirementsByID': 1,
            'groupOptions.value.filter': 1,
            'groups.value.filter': 1,
            'platformBadgeLightClass': 1,
            'providers.find': 1,
            'providers.some': 1,
            'ref': 1,
            'selectCreateProvider': 2,
            'selectedIds.value.includes': 1,
            't': 9,
            'watch': 1,
        }),
        ('<template:@click>', {'selectedIds = []': 1, 'showBulkEditModal = true': 1}),
        ('<template:@close>', {'showBulkEditModal = false': 1}),
        ('<template:@updated>', {'handleBulkUpdated': 1}),
        ('<template:@busy-change>', {'bulkActionBusy = $event': 1}),
        ('<template:@click>', {'refreshApiKeys': 1}),
        ('<template:@completed>', {'handleBulkCompleted': 1}),
        ('<template:@update:selected-ids>', {'selectedKeyIds = $event': 1}),
        ('<template:@update:selected-keys>', {'handleTableSelectionChange': 1}),
        ('changeGroup', {'balanceRequirementForGroup': 1, 'minimumBalanceErrorToast': 1}),
        ('handleBulkCompleted', {'loadApiKeys': 1}),
        ('handleSubmit', {'minimumBalanceErrorToast': 1}),
        ('handleTableSelectionChange', {'Set': 1, 'apiKeys.value.map': 1, 'keys.filter': 1, 'visibleKeyIds.has': 1}),
        ('loadApiKeys', {'Set': 1, 'response.items.map': 1, 'selectedKeyIds.value.filter': 1, 'visibleKeyIds.has': 1}),
        ('refreshApiKeys', {'loadApiKeys': 1}),
    ),
    'frontend/src/views/user/PaymentView.vue': _approved_call_deltas(
        ('<top-level>', {
            'appStore.showWarning': 2,
            'appendBackupChannelHint': 1,
            'available': 1,
            'available.some': 1,
            'checkout.value.plans.find': 1,
            'computed': 1,
            'createOrder': 1,
            'extractI18nErrorMessage': 1,
            'findPaymentChannel': 3,
            'groupPlans.filter': 1,
            'isPlanPurchasable': 2,
            'paymentAPI.getCheckoutInfo': 1,
            'paymentChannelSupports': 2,
            'paymentStore.createOrder': 1,
            'planAvailabilityError': 1,
            'router.replace': 1,
            'router.resolve': 1,
            'resolveFeatureFlag': 1,
            'synchronizePlanAvailability': 1,
            't': 2,
            'usePaymentChannelPricing': 1,
            'usePaymentChannelRecovery': 1,
            'useAlipayPaymentWarning': 1,
            'ref': 1,
            'watch': 1,
        }),
        ('<template:@cancel>', {
            'cancelAlipayWarning': 1,
            'cancelBepusdtNetworkSelection': 1,
        }),
        ('<template:@confirm>', {
            'confirmAlipayWarning': 1,
            'confirmBepusdtNetworkSelection': 1,
        }),
        ('<template:@select>', {'selectedChannelId = $event': 2}),
        ('applyScenarioError', {'appendBackupChannelHint': 1}),
        ('confirmSubscribe', {'appStore.showWarning': 1, 'beginOrder': 1, 'isPlanPurchasable': 1, 't': 1}),
        ('handleSubmitRecharge', {'beginOrder': 1}),
        ('beginOrder', {
            'createOrder': 1,
            'isBepusdtNativeChannel': 1,
            'requestAlipayWarning': 1,
        }),
        ('confirmBepusdtNetworkSelection', {'createOrder': 1}),
        ('isBepusdtNativeChannel', {'Array.isArray': 1}),
        ('selectPlan', {'appStore.showWarning': 1, 'isPlanPurchasable': 1, 't': 1}),
        ('selectPlanFromModal', {'appStore.showWarning': 1, 'isPlanPurchasable': 1, 't': 1}),
    ),
}

# Official upgrades can absorb a previously approved bridge helper into the
# Vendor implementation. Keep that structural change bound to the exact
# reviewed Vendor Commit instead of weakening the default call surface.
BASELINE_DELEGATE_VIEW_CALL_DELTAS: dict[
    tuple[str, str], tuple[tuple[str, str], ...]
] = {
    (
        "e803e3851c0a7e222cfadeafad7b8636ab959d11",
        "backend/internal/service/payment_config_service.go",
    ): _approved_call_deltas(
        ("GetPaymentConfig", {
            "fmt.Errorf": 1,
            "paymentchannels.ParseChannelSettings": 1,
        }),
        ("UpdatePaymentConfig", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "paymentchannels.SerializeChannelSettings": 1,
        }),
    ),
    (
        "073e92d17178a1ccdb0a27017f572f10c9c7ab62",
        "backend/internal/service/payment_config_service.go",
    ): _approved_call_deltas(
        ("GetPaymentConfig", {
            "fmt.Errorf": 1,
            "paymentchannels.ParseChannelSettings": 1,
        }),
        ("UpdatePaymentConfig", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "paymentchannels.SerializeChannelSettings": 1,
        }),
    ),
    (
        "93c32fa1a2450351561abc46156d2e28cb5f74ca",
        "backend/internal/service/openai_gateway_scheduling.go",
    ): _approved_call_deltas(
        ("isOpenAICompatibleAccountEligibleForRequestBeforeProfit", {
            "modelAccessBlocksOpenAIAccount": 1,
        }),
        ("modelAccessBlocksOpenAIAccount", {
            "CheckOpenAIAccountModelAccess": 1,
            "Empty": 1,
            "groupmodelaccess.FromContext": 1,
        }),
        ("resolveOpenAIAccountModelForAccess", {
            "groupmodelaccess.FallbackModel": 1,
            "groupmodelaccess.RequestModel": 1,
            "normalizeOpenAIModelForUpstream": 1,
            "resolveOpenAICompactForwardModel": 1,
            "resolveOpenAIForwardModel": 1,
            "strings.TrimSpace": 1,
        }),
        ("resolveOpenAIAccountUpstreamModelForRequest", {
            "normalizeOpenAIModelForUpstream": 1,
        }),
    ),
    (
        "073e92d17178a1ccdb0a27017f572f10c9c7ab62",
        "backend/internal/service/openai_gateway_scheduling.go",
    ): _approved_call_deltas(
        ("isOpenAICompatibleAccountEligibleForRequestBeforeProfit", {
            "modelAccessBlocksOpenAIAccount": 1,
        }),
        ("modelAccessBlocksOpenAIAccount", {
            "CheckOpenAIAccountModelAccess": 1,
            "Empty": 1,
            "groupmodelaccess.FromContext": 1,
        }),
        ("resolveOpenAIAccountModelForAccess", {
            "groupmodelaccess.FallbackModel": 1,
            "groupmodelaccess.RequestModel": 1,
            "normalizeOpenAIModelForUpstream": 1,
            "resolveOpenAICompactForwardModel": 1,
            "resolveOpenAIForwardModel": 1,
            "strings.TrimSpace": 1,
        }),
    ),
    (
        "c043c24774228ba891ddf90d783aa6dc7d0855b5",
        "backend/internal/service/payment_config_service.go",
    ): _approved_call_deltas(
        ("GetPaymentConfig", {
            "fmt.Errorf": 1,
            "paymentchannels.ParseChannelSettings": 1,
        }),
        ("UpdatePaymentConfig", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "paymentchannels.SerializeChannelSettings": 1,
        }),
    ),
    (
        "f0e7a9c7a23a7d02fb159b62fa809621eb0475a6",
        "backend/internal/service/payment_config_service.go",
    ): _approved_call_deltas(
        ("GetPaymentConfig", {
            "fmt.Errorf": 1,
            "paymentchannels.ParseChannelSettings": 1,
        }),
        ("UpdatePaymentConfig", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "paymentchannels.SerializeChannelSettings": 1,
        }),
    ),
    (
        "155c494964c3ea6ecc31f52679525c1034bf0f16",
        "backend/internal/service/payment_config_service.go",
    ): _approved_call_deltas(
        ("GetPaymentConfig", {
            "fmt.Errorf": 1,
            "paymentchannels.ParseChannelSettings": 1,
        }),
        ("UpdatePaymentConfig", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "paymentchannels.SerializeChannelSettings": 1,
        }),
    ),
    (
        "29009f0b2ea14edf3b11ae2564fb617ff91a03b4",
        "backend/internal/service/payment_config_service.go",
    ): _approved_call_deltas(
        ("GetPaymentConfig", {
            "fmt.Errorf": 1,
            "paymentchannels.ParseChannelSettings": 1,
        }),
        ("UpdatePaymentConfig", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "paymentchannels.SerializeChannelSettings": 1,
        }),
    ),
    (
        "93c32fa1a2450351561abc46156d2e28cb5f74ca",
        "backend/internal/service/payment_config_service.go",
    ): _approved_call_deltas(
        ("GetPaymentConfig", {
            "fmt.Errorf": 1,
            "paymentchannels.ParseChannelSettings": 1,
        }),
        ("UpdatePaymentConfig", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "paymentchannels.SerializeChannelSettings": 1,
        }),
    ),
}

# Official v0.1.178 keeps the same reviewed Custom call surface for these
# bridges. Bind the approval to the exact new Vendor commit so later upstream
# changes cannot inherit it implicitly.
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e0c48a19ed794a565e3858662520afe0a1f9f0ba",
    "backend/internal/service/payment_config_service.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "073e92d17178a1ccdb0a27017f572f10c9c7ab62",
    "backend/internal/service/payment_config_service.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "75f88be5f75c27771836b586f7de1503afa0e3bc",
    "backend/internal/service/payment_config_service.go",
)] = _approved_call_deltas(
    ("GetPaymentConfig", {
        "fmt.Errorf": 1,
        "paymentchannels.ParseChannelSettings": 1,
    }),
    ("UpdatePaymentConfig", {
        "err.Error": 1,
        "infraerrors.BadRequest": 1,
        "paymentchannels.SerializeChannelSettings": 1,
    }),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e0c48a19ed794a565e3858662520afe0a1f9f0ba",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "073e92d17178a1ccdb0a27017f572f10c9c7ab62",
    "backend/internal/service/openai_gateway_scheduling.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "75f88be5f75c27771836b586f7de1503afa0e3bc",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = _approved_call_deltas(
    ("isOpenAICompatibleAccountEligibleForRequestBeforeProfit", {
        "modelAccessBlocksOpenAIAccount": 1,
    }),
    ("modelAccessBlocksOpenAIAccount", {
        "CheckOpenAIAccountModelAccess": 1,
        "Empty": 1,
        "groupmodelaccess.FromContext": 1,
    }),
    ("resolveOpenAIAccountModelForAccess", {
        "groupmodelaccess.FallbackModel": 1,
        "groupmodelaccess.RequestModel": 1,
        "normalizeOpenAIModelForUpstream": 1,
        "resolveOpenAICompactForwardModel": 1,
        "resolveOpenAIForwardModel": 1,
        "strings.TrimSpace": 1,
    }),
)

# Control-flow additions in delegate/view bridges use an exact structural
# allowlist. Keeping the owning function and complete trimmed statement makes
# renames, additional branches, and moved orchestration fail even when the TSV
# line budget and shadow mapping are updated.
APPROVED_DELEGATE_VIEW_CONTROL: dict[str, tuple[tuple[str, str], ...]] = {
    "backend/internal/handler/admin/subscription_handler.go": (
        ("BulkResetQuota", "for _, subscriptionID := range req.SubscriptionIDs {"),
        ("BulkResetQuota", "if err := c.ShouldBindJSON(&req); err != nil {"),
        ("BulkResetQuota", "if len(req.SubscriptionIDs) > subscriptionbulkreset.MaxBatchSize {"),
        ("BulkResetQuota", "if !ok {"),
        ("BulkResetQuota", "if err != nil {"),
        ("BulkResetQuota", "if err != nil {"),
        ("BulkResetQuota", 'if idempotencyKey == "" {'),
        ("BulkResetQuota", "if subscriptionID <= 0 {"),
        ("ResetQuota", 'if idempotencyKey == "" {'),
        ("ResetQuota", "if !ok {"),
        ("ResetQuota", "if err != nil {"),
        ("ResetQuota", "if err != nil {"),
        ("ResetQuota", "if err != nil {"),
        ("ResetQuota", "if execErr != nil {"),
        ("ResetQuota", "if resetter == nil {"),
        ("ListBulkResetQuotaCandidates", "if err != nil {"),
        ("UpdateCurrentCycleBulkResetEligibility", "if err != nil || subscriptionID <= 0 {"),
        ("UpdateCurrentCycleBulkResetEligibility", "if err := c.ShouldBindJSON(&req); err != nil {"),
        ("UpdateCurrentCycleBulkResetEligibility", "if err := h.bulkResetService.UpdateCurrentCycleManualEligibility(c.Request.Context(), subscriptionID, *req.Enabled); err != nil {"),
        ("UpdateCurrentCycleBulkResetEligibility", "if err != nil {"),
    ),
    "backend/internal/handler/admin/setting_handler.go": (
        ("GetSettings", "if err != nil {"),
    ),
    "backend/internal/service/idempotency.go": (
        ("Execute", "if err != nil {"),
        ("Execute", "if opts.ExecutionTimeout > 0 {"),
        ("Execute", "if opts.ExecutionTimeout > 0 {"),
        ("Execute", "if opts.ExecutionTimeout > 0 {"),
        ("Execute", "if markErr := c.repo.MarkFailedRetryable(persistCtx, record.ID, reason, backoffUntil, expiresAt); markErr != nil {"),
        ("Execute", "if markErr := c.repo.MarkSucceeded(persistCtx, record.ID, 200, storedBody, expiresAt); markErr != nil {"),
    ),
    "backend/internal/handler/admin/setting_handler_update.go": (
        ("UpdateSettings", "if err != nil {"),
        ("buildSettingKeyByJSONName", "if field.Type.Kind() == reflect.Pointer {"),
    ),
    "backend/internal/handler/admin/system_handler.go": (
        ("PerformUpdate", "if errors.Is(err, customupdater.ErrNoUpdateAvailable) {"),
        ("Rollback", "if err := c.ShouldBindJSON(&req); err != nil {"),
        ("Rollback", 'if targetVersion == "" {'),
    ),
    "backend/internal/handler/api_key_handler.go": (
        ("GetAvailableGroups", "for i := range options {"),
        ("GetAvailableGroups", "if requirement := options[i].BalanceRequirement; requirement != nil {"),
    ),
    "backend/internal/handler/auth_wechat_oauth.go": (
        ("WeChatPaymentOAuthStart", 'if contextToken := strings.TrimSpace(c.Query("payment_context_token")); contextToken != "" {'),
        ("WeChatPaymentOAuthStart", "if parseErr != nil {"),
        ("WeChatPaymentOAuthStart", 'if paymentContext.PaymentType == "" {'),
        ("WeChatPaymentOAuthStart", 'if paymentContext.ProviderKey != "" && paymentContext.ProviderKey != payment.TypeWxpay {'),
        ("WeChatPaymentOAuthCallback", 'if paymentContext.ProviderKey != "" && paymentContext.ProviderKey != payment.TypeWxpay {'),
    ),
    "backend/internal/handler/channel_monitor_user_handler.go": (
        ("SetGroupRateResolver", "if h == nil {"),
        ("List", "if h.groupRateResolver != nil {"),
        ("List", "if rate, ok := groupRates[v.ID]; ok {"),
    ),
    "backend/internal/handler/gateway_handler.go": (
        ("billingErrorDetails", "if pkgerrors.Reason(err) == groupaccess.MinimumBalanceNotMetReason {"),
    ),
    "backend/internal/handler/openai_gateway_handler.go": (
        ("rejectIfCyberSessionBlocked", "if h.contentModerationService == nil ||"),
        ("recordCyberPolicyIfMarked", 'if cyberPolicyInScope && gwSvc != nil && cyberBlockKey != "" {'),
    ),
    "backend/internal/handler/payment_handler.go": (
        ("GetCheckoutInfo", "if err != nil {"),
        ("GetCheckoutInfo", "if err != nil {"),
        ("applyWeChatPaymentResumeClaims", 'if providerKey != "" {'),
        ("applyWeChatPaymentResumeClaims", 'if req.ProviderKey != "" && !strings.EqualFold(strings.TrimSpace(req.ProviderKey), providerKey) {'),
        ("applyWeChatPaymentResumeClaims", "if !paymentchannels.IsValidSelection(paymentType, providerKey) {"),
        ("applyWeChatPaymentResumeClaims", "if claims.FeeRate != nil {"),
        ("applyWeChatPaymentResumeClaims", "if math.IsNaN(*claims.FeeRate) || math.IsInf(*claims.FeeRate, 0) || *claims.FeeRate < 0 || *claims.FeeRate > 100 {"),
    ),
    "backend/internal/handler/payment_webhook_handler.go": (
        ("extractOutTradeNo", 'if outTradeNo := values.Get("out_trade_no"); outTradeNo != "" {'),
        ("extractOutTradeNo", "if err := json.Unmarshal([]byte(rawBody), &payload); err == nil {"),
        ("handleNotify", 'if providerKey == payment.TypeEasyPay && strings.HasPrefix(strings.TrimSpace(rawBody), "{") {'),
        ("handleNotify", 'if notification != nil && notification.Metadata["protocol"] == paymentchannels.EasyPayProtocolBepusdt {'),
    ),
    "backend/internal/payment/provider/easypay.go": (
        ("CancelPayment", "if !paymentchannels.IsBepusdtNativeConfig(e.config) {"),
        ("CancelPayment", "if err != nil {"),
        ("CreatePayment", "if paymentchannels.IsBepusdtNativeConfig(e.config) {"),
        ("NewEasyPay", "for _, k := range []string{\"notifyUrl\", \"returnUrl\"} {"),
        ("NewEasyPay", "for _, k := range []string{\"pid\", \"pkey\", \"notifyUrl\", \"returnUrl\"} {"),
        ("NewEasyPay", "if _, err := paymentchannels.ParseBepusdtNetworks(config[paymentchannels.BepusdtNetworksConfigKey]); err != nil {"),
        ("NewEasyPay", "if err != nil {"),
        ("NewEasyPay", "if protocol == paymentchannels.EasyPayProtocolBepusdt {"),
        ("NewEasyPay", "if strings.TrimSpace(config[\"apiBase\"]) == \"\" {"),
        ("NewEasyPay", "if strings.TrimSpace(config[k]) == \"\" {"),
        ("NewEasyPay", "if strings.TrimSpace(config[k]) == \"\" {"),
        ("NewEasyPay", "if strings.TrimSpace(config[paymentchannels.EasyPayAPITokenConfigKey]) == \"\" {"),
        ("QueryOrder", "if err != nil {"),
        ("QueryOrder", "if err != nil {"),
        ("QueryOrder", "if paymentchannels.IsBepusdtNativeConfig(e.config) {"),
        ("QueryOrder", "switch response.Status {"),
        ("Refund", "if paymentchannels.IsBepusdtNativeConfig(e.config) {"),
        ("SupportedTypes", "if paymentchannels.IsBepusdtNativeConfig(e.config) {"),
        ("VerifyNotification", "if err != nil {"),
        ("VerifyNotification", "if notification.Status == 2 {"),
        ("VerifyNotification", "if paymentchannels.IsBepusdtNativeConfig(e.config) {"),
        ("createBepusdtPayment", "if err != nil {"),
        ("createBepusdtPayment", "if err != nil {"),
        ("createBepusdtPayment", "if err != nil || amount <= 0 {"),
        ("createBepusdtPayment", "if err := paymentchannels.ValidateBepusdtPaymentNetwork(e.config, req.PaymentType, req.PaymentNetwork); err != nil {"),
        ("createBepusdtPayment", "if notifyURL == \"\" {"),
        ("createBepusdtPayment", "if timeout < 120 {"),
    ),
    "backend/internal/payment/load_balancer.go": (
        ("SelectInstance", "if err != nil {"),
        ("SelectInstanceForNetwork", "if result.UsageLoadError != nil {"),
        ("SelectInstanceForNetwork", "for _, rejection := range result.LimitRejections {"),
        ("SelectInstance", "if result.UsageLoadError != nil {"),
        ("SelectInstance", "for _, rejection := range result.LimitRejections {"),
        ("instanceCoordinator", "if lb.coordinator == nil {"),
        ("paymentSelectionFromCustom", "if selection == nil {"),
        ("customSelectionFromPayment", "if selection == nil {"),
        ("LoadEnabledInstances", 'if providerKey != "" {'),
        ("LoadEnabledInstances", "if err != nil {"),
        ("LoadEnabledInstances", "for _, instance := range instances {"),
        ("LoadEnabledInstances", "if err != nil {"),
        ("LoadInstance", "if err != nil {"),
        ("LoadInstance", "if dbent.IsNotFound(err) {"),
        ("LoadDailyUsage", "if err := lb.db.PaymentOrder.Query()."),
        ("LoadDailyUsage", "for _, item := range rows {"),
        ("paymentInstanceRecord", "if instance == nil {"),
        ("paymentInstanceRecord", "if err != nil {"),
    ),
    "backend/internal/service/admin_group.go": (
        ("compositeDefaultModelsListCandidateIDs", "for _, platform := range []string{PlatformAnthropic, PlatformGemini, PlatformOpenAI, PlatformAntigravity, PlatformGrok, PlatformKimi, PlatformZhipu, PlatformDeepseek, PlatformMiniMax, PlatformOpenCodeGo} {"),
        ("AdminUpdateAPIKeyGroupID", "if (*groupID == 0 && apiKey.GroupID == nil) ||"),
        ("AdminUpdateAPIKeyGroupID", "if err := s.apiKeyRepo.Update(ctx, apiKey, APIKeyUpdateFields{GroupID: true}); err != nil {"),
        ("AdminUpdateAPIKeyGroupID", "if s.authCacheInvalidator != nil {"),
        ("AdminUpdateAPIKeyGroupID", "if err := s.checkGroupMinimumBalanceForUser(ctx, apiKey.UserID, group); err != nil {"),
        ("CreateGroup", "if math.IsNaN(input.MinimumBalance) || math.IsInf(input.MinimumBalance, 0) || input.MinimumBalance < 0 {"),
        ("ReplaceUserGroup", "if migrated > 0 {"),
        ("ReplaceUserGroup", "if err := s.checkGroupMinimumBalanceForUser(opCtx, userID, newGroup); err != nil {"),
        ("ReplaceUserGroup", "if err := s.userRepo.AddGroupToAllowedGroups(opCtx, userID, newGroupID); err != nil {"),
        ("UpdateGroup", "if input.MinimumBalance != nil {"),
        ("UpdateGroup", "if math.IsNaN(*input.MinimumBalance) || math.IsInf(*input.MinimumBalance, 0) || *input.MinimumBalance < 0 {"),
        ("checkGroupMinimumBalanceForUser", "if group == nil || group.MinimumBalance <= 0 {"),
        ("checkGroupMinimumBalanceForUser", "if s.userRepo == nil {"),
        ("checkGroupMinimumBalanceForUser", "if err != nil {"),
    ),
    "backend/internal/service/api_key_service.go": (
        ("Create", "if err := groupaccess.CheckMinimumBalance(group.ID, group.Name, user.Balance, group.MinimumBalance); err != nil {"),
        ("Update", "if groupChanged {"),
        ("Update", "if err != nil {"),
        ("Update", "if err != nil {"),
        ("Update", "if !s.canUserBindGroup(ctx, user, group) {"),
        ("Update", "if err := groupaccess.CheckMinimumBalance(group.ID, group.Name, user.Balance, group.MinimumBalance); err != nil {"),
        ("GetAvailableGroupOptions", "if err != nil {"),
        ("GetAvailableGroupOptions", "for i := range groups {"),
        ("GetAvailableGroupOptions", "if groups[i].MinimumBalance > 0 {"),
    ),
    "backend/internal/service/batch_image_public.go": (
        ("Submit", "if err != nil {"),
        ("Submit", "if group != nil && group.MinimumBalance > 0 {"),
        ("Submit", "if s.UserRepo == nil {"),
        ("Submit", "if err != nil {"),
        ("Submit", "if err := groupaccess.CheckMinimumBalance(group.ID, group.Name, user.Balance, group.MinimumBalance); err != nil {"),
        ("ListModels", "if _, err := s.ensureGroupAllowsBatchImage(ctx, owner.GroupID); err != nil {"),
    ),
    "backend/internal/service/billing_cache_service.go": (
        ("LoadMinimumBalanceGroup", "if err != nil || group == nil {"),
        ("CheckBillingEligibility", "if err != nil {"),
        ("CheckBillingEligibility", "if !groupMinimumBalanceEnabled && s.circuitBreaker != nil && !s.circuitBreaker.Allow() {"),
        ("checkCustomMinimumBalanceEligibility", "if loader, ok := s.apiKeyRateLimitLoader.(groupMinimumBalanceLoader); ok {"),
        ("checkCustomMinimumBalanceEligibility", "if s.circuitBreaker != nil {"),
        ("checkCustomMinimumBalanceEligibility", "if user != nil {"),
        ("checkCustomMinimumBalanceEligibility", 'if forcePlatform, ok := ctx.Value(ctxkey.ForcePlatform).(string); ok && forcePlatform != "" {'),
        ("checkCustomMinimumBalanceEligibility", "if err == nil {"),
        ("checkCustomMinimumBalanceEligibility", "if errors.Is(err, groupaccess.ErrCircuitOpen) {"),
        ("checkCustomMinimumBalanceEligibility", "if errors.As(err, &dependencyErr) {"),
        ("checkCustomMinimumBalanceEligibility", "if dependencyErr.Kind == groupaccess.DependencyBalanceLoad && user != nil {"),
        ("minimumBalanceGroupSnapshot", "if group == nil {"),
    ),
    "backend/internal/service/channel_monitor_service.go": (
        ("cloneFloat64Pointer", "if value == nil {"),
        ("validateGroupRateOverride", "if !channelmonitorratedisplay.ValidOverride(value) {"),
        ("validateGroupRateDisplayTemplate", "if _, ok := channelmonitorratedisplay.NormalizeTemplate(value); !ok {"),
        ("validateCreateParams", "if err := validateGroupRateOverride(p.GroupRateOverride); err != nil {"),
        ("validateCreateParams", "if err := validateGroupRateDisplayTemplate(p.GroupRateDisplayTemplate); err != nil {"),
        ("applyMonitorUpdate", "if p.ClearGroupRateOverride {"),
        ("applyMonitorUpdate", "} else if p.GroupRateOverride != nil {"),
        ("applyMonitorUpdate", "if err := validateGroupRateOverride(p.GroupRateOverride); err != nil {"),
        ("applyMonitorUpdate", "if p.GroupRateDisplayTemplate != nil {"),
        ("applyMonitorUpdate", "if err := validateGroupRateDisplayTemplate(*p.GroupRateDisplayTemplate); err != nil {"),
    ),
    "backend/internal/service/content_moderation.go": (
        ("Check", "if !inAPIAuditScope {"),
        ("Check", "if cfg.Mode == ContentModerationModePreBlock {"),
        ("RecordCyberPolicyEvent", "if err := s.sendCyberPolicyEmail(ctx, cfg, log); err != nil {"),
        ("UpdateConfig", "if input.APIAuditScope != nil {"),
        ("UpdateConfig", "if input.APIAuditBanEnabled != nil {"),
        ("UpdateConfig", "if input.APIAuditBanThreshold != nil {"),
        ("UpdateConfig", "if err := validateContentModerationAPIAuditBanThreshold(*input.APIAuditBanThreshold); err != nil {"),
        ("UpdateConfig", "if input.UserBanThresholds != nil {"),
        ("UpdateConfig", "if err := s.reconcileDeletedContentModerationGroups(ctx, persistedCfg, cfg); err != nil {"),
        ("applyFlaggedAccountSideEffects", "if n, err := s.countFlaggedByUserSince(ctx, *log.UserID, since, cfg.CyberPolicyExcludeFromBanCount); err == nil {"),
        ("applyFlaggedAccountSideEffects", "if cfg.AutoBanEnabled && evaluation.Reached && s.userRepo != nil {"),
        ("normalize", "if validateContentModerationAPIAuditBanThreshold(cfg.APIAuditBanThreshold) != nil {"),
        ("parseContentModerationConfig", "if err := json.Unmarshal([]byte(raw), &fields); err == nil {"),
        ("parseContentModerationConfig", 'if _, ok := fields["api_audit_ban_threshold"]; !ok {'),
        ("RecordCyberPolicyEvent", "if s.tryRecordCustomCyberPolicyEvent(ctx, in) {"),
        ("validateConfig", "for _, groupID := range cfg.APIAuditScope.GroupIDs {"),
        ("validateConfig", "if !cfg.APIAuditScope.AllInScope && s.groupRepo != nil {"),
        ("validateConfig", "if _, err := s.groupRepo.GetByIDLite(ctx, groupID); err != nil {"),
        ("validateConfig", "if err := validateContentModerationAPIAuditScope(cfg, requireAPIAuditScope); err != nil {"),
        ("validateConfig", "if err := validateContentModerationAPIAuditBanThreshold(cfg.APIAuditBanThreshold); err != nil {"),
        ("validateConfig", "if err := validateContentModerationUserBanThresholdOverrides(cfg.UserBanThresholds); err != nil {"),
        ("worker", "if latestSnapshot, latestErr := s.loadRuntimeSnapshot(ctx); latestErr == nil && latestSnapshot != nil && latestSnapshot.config != nil {"),
        ("worker", "if !cfg.includesAPIAuditGroup(task.input.GroupID) {"),
    ),
    "backend/internal/service/content_moderation_email.go": (
        ("buildCyberPolicyNoticeEmailBody", "if cfg != nil && cfg.BanThreshold > 0 {"),
    ),
    "backend/internal/service/payment_config_limits.go": (
        ("GetAvailableMethodOptions", "if err != nil {"),
        ("ValidateMethodProviderCurrencyConsistency", 'if providerKey == "" {'),
        ("ValidateMethodProviderCurrencyConsistency", 'if method == "" || s == nil || s.entClient == nil {'),
        ("ValidateMethodProviderCurrencyConsistency", "if err != nil {"),
        ("ValidateMethodProviderCurrencyConsistency", "if conflict, ok := err.(*paymentchannels.CurrencyConflictError); ok {"),
        ("HasConfiguredProviderPaymentType", 'if method == "" || providerKey == "" || s == nil || s.entClient == nil {'),
        ("HasConfiguredProviderPaymentType", "if err != nil {"),
        ("pcPaymentProviderRecords", "for _, instance := range instances {"),
        ("pcPaymentProviderRecords", "if instance == nil {"),
        ("pcPaymentProviderRecords", "if decrypted, err := s.decryptConfig(instance.Config); err == nil && decrypted != nil {"),
    ),
    "backend/internal/service/payment_config_providers.go": (
        ("validateEasyPayCustomMethods", "switch paymentchannels.ClassifyEasyPayCustomType(method.Type) {"),
        ("CreateProviderInstance", "if err := validateEasyPayNativeInstance(req.Config, typesStr, req.PaymentMode, req.RefundEnabled); err != nil {"),
        ("UpdateProviderInstance", "if err := validateEasyPayNativeInstance(configToValidate, nextSupportedTypes, nextPaymentMode, nextRefundEnabled); err != nil {"),
        ("UpdateProviderInstance", "if req.PaymentMode != nil {"),
        ("UpdateProviderInstance", "if req.RefundEnabled != nil {"),
        ("validateEasyPayCustomMethods", "if err != nil {"),
        ("validateEasyPayCustomMethods", "if isNative && strings.EqualFold(supportedType, paymentchannels.BepusdtPaymentType) {"),
        ("validateEasyPayCustomMethods", "if isNative && strings.TrimSpace(config[\"customMethods\"]) != \"\" {"),
        ("validateEasyPayNativeInstance", "if err := paymentchannels.ValidateBepusdtProviderMode(config, supportedTypes, paymentMode, refundEnabled); err != nil {"),
    ),
    "backend/internal/service/payment_config_plans.go": (
        ("CreatePlan", "if err != nil {"),
        ("CreatePlan", "if err := subscriptioninventory.ValidateConfiguredQuantity(req.RemainingQuantity, soldOutAction); err != nil {"),
        ("CreatePlan", "if err := subscriptioninventory.ValidateRenewalGraceDays(req.RenewalGraceDays); err != nil {"),
        ("validatePlanPatch", "if req.RenewalGraceDays != nil {"),
        ("validatePlanPatch", "if err := subscriptioninventory.ValidateRenewalGraceDays(*req.RenewalGraceDays); err != nil {"),
        ("validatePlanPatch", "if req.RemainingQuantity.Present {"),
        ("validatePlanPatch", "if err := subscriptioninventory.ValidateSoldOutActionPatch(req.SoldOutAction); err != nil {"),
    ),
    "backend/internal/service/payment_fulfillment.go": (
        ("ensurePaymentSubscriptionAssigned", "if err := subscriptioninventory.ConsumeForFulfillment(txCtx, txClient, o.ID); err != nil {"),
    ),
    "backend/internal/service/payment_refund.go": (
        ("applyRefundFinalDeduction", "if err := s.subscriptionSvc.FinalizeSubscriptionRefundDeduction(ctx, p.SubscriptionID, -p.SubDaysToDeduct); err != nil {"),
        ("RollbackRefund", "if err != nil {"),
        ("RollbackRefund", "if p.SubscriptionTermSnapshot != nil {"),
    ),
    "backend/internal/service/subscription_service.go": (
        ("AdjustSubscriptionForRefund", "if !ok {"),
        ("AdminResetQuota", "if repo, ok := s.userSubRepo.(UserSubscriptionCustomRepository); ok {"),
        ("AdminResetQuota", "if err != nil {"),
        ("AdminResetQuotaIdempotent", "if !ok {"),
        ("AdminResetQuotaIdempotent", "if err != nil {"),
        ("AdminResetQuotaIfBulkEligible", "if !ok {"),
        ("AdminResetQuotaIfBulkEligible", "if err != nil {"),
        ("AdminResetQuotaIfBulkEligible", "if result != nil {"),
        ("EnsureWindowMaintenance", "if repo, ok := s.userSubRepo.(UserSubscriptionCustomRepository); ok {"),
        ("EnsureWindowMaintenance", "if err != nil {"),
        ("ExtendSubscription", "if repo, ok := s.userSubRepo.(UserSubscriptionCustomRepository); ok {"),
        ("ExtendSubscription", "if err != nil {"),
        ("ExtendSubscription", "if err != nil {"),
        ("ExtendSubscription", "if !newExpiresAt.After(now) {"),
        ("ExtendSubscription", "if days < -MaxValidityDays {"),
        ("ExtendSubscription", "if days > MaxValidityDays {"),
        ("ExtendSubscription", "if err := s.userSubRepo.ExtendExpiry(txCtx, subscriptionID, newExpiresAt); err != nil {"),
        ("ExtendSubscription", "if err := s.userSubRepo.UpdateStatus(txCtx, subscriptionID, SubscriptionStatusActive); err != nil {"),
        ("ExtendSubscription", "if isExpired && days < 0 {"),
        ("ExtendSubscription", "if isExpired {"),
        ("ExtendSubscription", "if newExpiresAt.After(MaxExpiresAt) {"),
        ("ExtendSubscription", "if s.now != nil {"),
        ("ExtendSubscription", "if sub.Status == SubscriptionStatusExpired {"),
        ("FinalizeSubscriptionRefundDeduction", "if !ok {"),
        ("FinalizeSubscriptionRefundDeduction", "if errors.Is(err, ErrAdjustWouldExpire) {"),
        ("RestoreSubscriptionTermAfterRefund", "if !ok {"),
        ("RestoreSubscriptionTermAfterRefund", "if err != nil {"),
        ("assignOrExtendSubscription", "if err := s.updateExistingSubscriptionTerm(ctx, existingSub.ID, validityDays, input.Notes, input.CycleSourceType, input.CycleSourceRef, input.AllowBulkQuotaReset, false); err != nil {"),
        ("assignSubscriptionWithReuse", "if err := s.updateExistingSubscriptionTerm(ctx, sub.ID, validityDays, input.Notes, input.CycleSourceType, input.CycleSourceRef, input.AllowBulkQuotaReset, true); err != nil {"),
        ("detectAssignSemanticConflict", "if existing.ManualBulkQuotaResetEnabled != input.AllowBulkQuotaReset {"),
        ("invalidateAdjustedSubscriptionCache", "if sub == nil {"),
        ("invalidateAdjustedSubscriptionCache", "if s.billingCacheService != nil {"),
        ("normalizeExpiredWindowsAt", "if subscriptionquota.NeedsAdvance(sub.CurrentCycleEndsAt, sub.ExpiresAt, now) {"),
        ("updateExistingSubscriptionTerm", "if repo, ok := s.userSubRepo.(UserSubscriptionCustomRepository); ok {"),
        ("updateExistingSubscriptionTerm", "if s.now != nil {"),
        ("ValidateAndCheckLimits", "if subscriptionquota.NeedsAdvance(sub.CurrentCycleEndsAt, sub.ExpiresAt, now) {"),
    ),
    "backend/internal/service/payment_config_service.go": (
        ("GetPaymentConfig", "if err != nil {"),
        ("UpdatePaymentConfig", "if req.ChannelSettings != nil {"),
        ("UpdatePaymentConfig", "if err != nil {"),
        ("setPaymentConfigValue", "if provided {"),
    ),
    "backend/internal/service/payment_order.go": (
        ("CreateOrder", 'if req.PaymentNetwork != "" && req.PaymentType != paymentchannels.BepusdtPaymentType {'),
        ("CreateOrder", "if _, cleanupErr := subscriptioninventory.TransitionPendingOrderAndRelease(ctx, s.entClient, order.ID, OrderStatusFailed); cleanupErr != nil {"),
        ("CreateOrder", "if preparation.OAuth != nil {"),
        ("HasConfiguredSelection", "if loader.service == nil || loader.service.configService == nil {"),
        ("LoadMethodCurrency", "if loader.service == nil || loader.service.configService == nil {"),
        ("SelectOrderInstance", 'if request.WeChatJSAPIAppID != "" {'),
        ("SelectOrderInstance", 'if network := strings.TrimSpace(request.PaymentNetwork); network != "" {'),
        ("SelectOrderInstance", 'if networkAware, ok := loader.service.loadBalancer.(payment.NetworkAwareLoadBalancer); ok {'),
        ("customOrderSelection", "if selection == nil {"),
        ("paymentSelectionFromOrder", "if selection == nil {"),
        ("invokeProvider", "if err := paymentchannels.NewOrderCoordinator(paymentOrderLoader{service: s}).RevalidateBeforeProvider("),
        ("buildWeChatOAuthRequiredResponse", "if err != nil {"),
        ("buildWeChatPaymentOAuthStartURL", 'if paymentContextToken = strings.TrimSpace(paymentContextToken); paymentContextToken != "" {'),
        ("buildWeChatPaymentOAuthStartURL", 'if providerKey := strings.TrimSpace(req.ProviderKey); providerKey != "" {'),
        ("createOrderInTx", "if err != nil {"),
        ("createOrderInTx", "if plan != nil {"),
        ("validateSubOrder", "if err != nil {"),
        ("buildPaymentOrderProviderSnapshot", 'if protocol, err := paymentchannels.NormalizeEasyPayProtocol(sel.Config[paymentchannels.EasyPayProtocolConfigKey]); err == nil {'),
        ("buildPaymentOrderProviderSnapshot", 'if protocol == paymentchannels.EasyPayProtocolBepusdt {'),
        ("buildPaymentOrderProviderSnapshot", 'if network := strings.TrimSpace(req.PaymentNetwork); network != "" {'),
        ("buildPaymentOrderProviderSnapshot", 'if mapped, ok := paymentchannels.BepusdtNetworkByCode(network); ok {'),
    ),
    "backend/internal/service/payment_resume_service.go": (
        ("SelectInstanceForNetwork", 'if providerKey != "" || (visibleMethod != payment.TypeAlipay && visibleMethod != payment.TypeWxpay) {'),
        ("SelectInstanceForNetwork", 'if networkAware, ok := lb.inner.(payment.NetworkAwareLoadBalancer); ok {'),
        ("SelectInstanceForNetwork", 'if networkAware, ok := lb.inner.(payment.NetworkAwareLoadBalancer); ok {'),
        ("SelectInstanceForNetwork", "if err != nil {"),
        ("SelectInstanceForNetwork", "if inst == nil {"),
        ("CreateWeChatPaymentOAuthToken", "if err != nil {"),
        ("ParseWeChatPaymentOAuthToken", "if err := s.ensureSigningKey(); err != nil {"),
        ("ParseWeChatPaymentOAuthToken", "if err := s.parseSignedToken(token, &claims); err != nil {"),
        ("ParseWeChatPaymentOAuthToken", "if claims.TokenType != paymentchannels.WeChatPaymentOAuthTokenType {"),
        ("ParseWeChatPaymentOAuthToken", 'if err := validatePaymentResumeExpiry(claims.ExpiresAt, "INVALID_WECHAT_PAYMENT_OAUTH_TOKEN", "wechat payment oauth token has expired"); err != nil {'),
        ("ParseWeChatPaymentOAuthToken", "if err != nil {"),
        ("CreateWeChatPaymentResumeToken", "if err := s.ensureSigningKey(); err != nil {"),
        ("CreateWeChatPaymentResumeToken", "if err != nil {"),
        ("ParseWeChatPaymentResumeToken", "if claims.TokenType != paymentchannels.WeChatPaymentResumeTokenType {"),
        ("ParseWeChatPaymentResumeToken", "if err != nil {"),
    ),
    "frontend/src/components/admin/monitor/MonitorFormDialog.vue": (
        ("handleSubmit", "if (groupRateError) {"),
    ),
    "frontend/src/components/payment/AmountInput.vue": (
        ("handleInput", "if (!amountPattern.value.test(val)) return"),
    ),
    "frontend/src/components/payment/PaymentProviderDialog.vue": (
        ("validateEasyPayCustomMethods", "switch (classifyEasyPayCustomType(method.type)) {"),
    ),
    "frontend/src/components/payment/paymentFlow.ts": (
        ("buildCreateOrderPayload", "if (input.providerKey?.trim()) {"),
        ("buildCreateOrderPayload", "if (input.paymentNetwork?.trim()) {"),
    ),
    "frontend/src/components/common/DataTable.vue": (
        ("toggleRowSelection", "if (!isRowSelectable(row)) return"),
    ),
    "frontend/src/components/payment/SubscriptionPlanCard.vue": (
        ("<top-level>", '<span v-if="soldOut" class="mt-1 inline-flex rounded-full bg-red-100 px-2 py-0.5 text-[11px] font-semibold text-red-700 dark:bg-red-900/30 dark:text-red-300">'),
        ("handleSelect", "if (purchaseDisabled.value) return"),
    ),
    "frontend/src/components/user/monitor/MonitorCard.vue": (
        ("<top-level>", "v-if=\"typeof item.group_rate_multiplier === 'number'\""),
    ),
    "frontend/src/features/channel-monitor-v2/RelayPulseMatrix.vue": (
        ("onMatrixWheel", "if (!pulse) return"),
    ),
    "frontend/src/views/admin/GroupsView.vue": (
        ("handleCreateGroup", "if (minimumBalance === null) {"),
        ("handleUpdateGroup", "if (minimumBalance === null) {"),
    ),
    "frontend/src/views/admin/SubscriptionsView.vue": (
        ("<top-level>", '<div v-if="batchAssignEnabled && assignUsers.length > 0" class="mt-2 space-y-2" data-test="assign-users">'),
        ("<top-level>", '<div v-if="batchAssignResult" class="space-y-2 text-sm" role="status" data-test="batch-assign-result">'),
        ("<top-level>", '<li v-for="(error, index) in batchAssignResult.errors" :key="index">{{ error }}</li>'),
        ("<top-level>", '<li v-for="user in assignUsers" :key="user.id" class="flex items-center justify-between gap-2 rounded-lg bg-gray-50 px-3 py-1 text-sm dark:bg-dark-700">'),
        ("<top-level>", '<p v-if="batchAssignEnabled" class="input-hint">{{ t(\'admin.subscriptions.batchAssign.hint\') }}</p>'),
        ("<top-level>", '<p v-if="batchAssignResult.failed_count > 0" class="input-hint">{{ t(\'admin.subscriptions.batchAssign.retryHint\') }}</p>'),
        ("<top-level>", '<ul v-if="batchAssignResult.errors.length" class="max-h-40 space-y-1 overflow-y-auto text-red-600 dark:text-red-400">'),
        ("<top-level>", 'v-for="action in bulkActions"'),
        ("<top-level>", 'v-if="bulkAction !== null"'),
        ("<top-level>", 'v-if="selectedCount > 0"'),
        ("closeAssignModal", "if (submitting.value) return"),
        ("debounceSearchUsers", "if (selectedUser.value && userSearchKeyword.value.trim() !== selectedUser.value.email) {"),
        ("handleAssignSubscription", "if (!Number.isInteger(assignForm.validity_days) || assignForm.validity_days < 1 || assignForm.validity_days > 36500) {"),
        ("handleAssignSubscription", "if (batchAssignEnabled.value ? assignUsers.value.length === 0 : !assignForm.user_id) {"),
        ("handleAssignSubscription", "if (batchAssignEnabled.value) {"),
        ("handleAssignSubscription", "if (result.success_count > 0) {"),
        ("handleAssignSubscription", "if (submitting.value) return"),
        ("selectUser", "if (assignUsers.value.length < 100 && !assignUsers.value.some((selected) => selected.id === user.id)) {"),
        ("selectUser", "if (batchAssignEnabled.value) {"),
        ("selectUser", "if (submitting.value) return"),
    ),
    "frontend/src/views/user/SubscriptionsView.vue": (
        ("<top-level>", "v-if=\"subscription.status === 'active' || subscription.status === 'expired'\""),
    ),
    "frontend/src/views/admin/affiliates/AdminAffiliateRecordsTable.vue": (
        ("<top-level>", '<div v-else-if="row.rebate_status === \'reversed\'" class="text-xs text-amber-600 dark:text-amber-400">'),
        ("<top-level>", '<div v-if="row.rebate_status === \'reversed\' && row.snapshot_available" class="max-w-64 text-xs text-gray-500 dark:text-dark-400">'),
        ("<top-level>", '<div v-if="row.reversal_reason" class="max-w-48 truncate text-xs text-gray-500 dark:text-dark-400" :title="row.reversal_reason">'),
        ("<top-level>", '<div v-if="row.reversed_at" class="text-xs text-gray-500 dark:text-dark-400">'),
        ("<top-level>", '<div v-if="row.reversed_by_user_id" class="text-xs text-gray-500 dark:text-dark-400">'),
        ("<top-level>", "v-if=\"props.type === 'rebates'\""),
        ("<top-level>", "v-if=\"props.type === 'rebates'\""),
        ("selectedRebateRecords", "if (props.type !== 'rebates') return []"),
    ),
    "frontend/src/views/admin/orders/AdminPaymentPlansView.vue": (
        ("toggleForSale", "if (!plan.for_sale && isPlanSoldOut(plan) && !canListSoldOutPlan(plan)) {"),
    ),
    "frontend/src/views/admin/orders/PlanEditDialog.vue": (
        ("buildPlanPayload", "if (!props.plan) {"),
        ("buildPlanPayload", "if (forSaleDirty.value) payload.for_sale = planForm.for_sale"),
        ("buildPlanPayload", "if (remainingQuantityDirty.value) payload.remaining_quantity = inventoryQuantityValue(remainingQuantityInput.value)"),
        ("buildPlanPayload", "if (planForm.sold_out_action !== initialSoldOutAction.value) payload.sold_out_action = planForm.sold_out_action"),
        ("buildPlanPayload", "if (planForm.allow_existing_user_renewal !== initialAllowExistingUserRenewal.value) payload.allow_existing_user_renewal = planForm.allow_existing_user_renewal"),
        ("buildPlanPayload", "if (planForm.renewal_grace_days !== initialRenewalGraceDays.value) payload.renewal_grace_days = planForm.renewal_grace_days"),
        ("handleRenewalEnabled", "if (!enabled && renewalGraceDaysError.value) {"),
        ("handleSavePlan", "if (remainingQuantityError.value) {"),
        ("handleSavePlan", "if (renewalGraceDaysError.value) {"),
        ("remainingQuantityError", "if (value === '' || isInventoryQuantity(value, allowZero) || isUnchangedSoldOutQuantity.value) return ''"),
        ("renewalGraceDaysError", "if (Number.isInteger(value) && value >= 0 && value <= 30) return ''"),
        ("togglePlanForSale", "if (!planForm.for_sale"),
    ),
    "frontend/src/views/admin/SettingsView.vue": (
        ("<top-level>", 'v-if="form.payment_enabled"'),
        ("saveSettings", "if ("),
    ),
    "frontend/src/views/user/KeysView.vue": (
        ("<top-level>", '<div v-if="selectedIds.length" class="flex flex-wrap items-center gap-3 text-sm">'),
        ("<top-level>", '<fieldset v-if="!showEditModal" data-tour="key-form-provider">'),
        ("<top-level>", 'v-for="platform in KEY_GROUP_PROVIDER_ICONS[provider.value]"'),
        ("<top-level>", 'v-for="provider in createProviderOptions"'),
        ("<top-level>", 'v-if="createProvider === provider.value"'),
        ("<top-level>", "if (!formGroupOptions.value.some((group) => group.value === formData.value.group_id)) {"),
        ("<top-level>", "if (!isOpen) return"),
        ("<top-level>", "if (!wasOpen || !providers.some((provider) => provider.value === createProvider.value && provider.count > 0)) {"),
        ("resetQuotaUsed", "if (!key) return"),
        ("resetQuotaUsed", "if (key.status !== updatedKey.status) {"),
        ("resetQuotaUsed", "if (selectedKey.value?.id === key.id) {"),
        ("<top-level>", 'v-if="row.group && balanceRequirementForGroup(row.group.id)"'),
        ("<top-level>", '<span v-if="option" class="flex min-w-0 items-center">'),
        ("<top-level>", 'v-if="(option as unknown as GroupOption).balanceRequirement"'),
        ("<top-level>", 'v-if="option.balanceRequirement"'),
        ("onFilterChange", "if (bulkActionBusy.value) return"),
        ("loadApiKeys", "if (!options.preserveSelection) {"),
        ("refreshApiKeys", "if (bulkActionBusy.value) return"),
        ("handleTableSelectionChange", "if (bulkActionBusy.value) return"),
        ("handleBulkCompleted", "if ("),
        ("handlePageChange", "if (bulkActionBusy.value) return"),
        ("handlePageSizeChange", "if (bulkActionBusy.value) return"),
        ("handleSort", "if (bulkActionBusy.value) return"),
        ("changeGroup", "if (newGroupId !== null && balanceRequirementForGroup(newGroupId)) return"),
        ("changeGroup", "} catch (error: unknown) {"),
    ),
    "frontend/src/views/user/PaymentView.vue": (
        ("<top-level>", '<div v-if="tabs.length === 0" class="card py-16 text-center">'),
        ("<top-level>", '<template v-else-if="activeTab === \'recharge\'">'),
        ("<top-level>", "if (available.some((tab) => tab.key === activeTab.value)) return"),
        ("<top-level>", "if (checkout.value.balance_disabled && subscriptionEnabled.value) {"),
        ("<top-level>", "if (leavingSubscription) selectedPlan.value = null"),
        ("<top-level>", "if (route.query.tab === 'subscription' && subscriptionEnabled.value) {"),
        ("<top-level>", "if (subscriptionEnabled.value) {"),
        ("tabs", "if (subscriptionEnabled.value) result.push({ key: 'subscription', label: t('payment.tabSubscribe') })"),
        ("beginOrder", "if (isBepusdtNativeChannel()) {"),
        ("confirmBepusdtNetworkSelection", "if (!pending) return"),
        ("<top-level>", '<div v-if="enabledChannelIds.length === 0" class="card py-16 text-center">'),
        ("<top-level>", '<div v-if="enabledChannelIds.length >= 1" class="card p-6">'),
        ("<top-level>", '<div v-if="enabledChannelIds.length >= 1" class="card p-6">'),
        ("<top-level>", "if (enabledChannelIds.value.length) {"),
        ("<top-level>", "if (restoredChannel) {"),
        ("<top-level>", "if (!isPlanPurchasable(plan)) {"),
        ("<top-level>", "if (orderType === 'subscription' && !options.isResume) {"),
        ("<top-level>", "if (purchasablePlans.length === 1) {"),
        ("<top-level>", "} else if (groupPlans.length > 0) {"),
        ("<top-level>", "if (availabilityError) {"),
        ("<top-level>", "} else if (apiErr.reason === 'TOO_MANY_PENDING') {"),
        ("<top-level>", "if (selectedPlan.value?.id === planId) selectedPlan.value = null"),
        ("confirmSubscribe", "if (!isPlanPurchasable(selectedPlan.value)) {"),
        ("selectPlan", "if (!isPlanPurchasable(plan)) {"),
        ("selectPlanFromModal", "if (!isPlanPurchasable(plan)) {"),
    ),
}

BASELINE_DELEGATE_VIEW_CONTROL: dict[
    tuple[str, str], tuple[tuple[str, str], ...]
] = {
    # Official v0.1.176 absorbed the standalone Grok search implementation
    # into the Vendor source.  These two statements remain the reviewed
    # Custom security/model-access bridge in the candidate tree and are bound
    # to the exact Vendor commit so a later upstream rewrite cannot inherit
    # this approval implicitly.
    (
        "e803e3851c0a7e222cfadeafad7b8636ab959d11",
        "backend/internal/handler/gateway_web_search.go",
    ): (
        (
            "WebSearch",
            "if service.IsGroupModelBlockedError(err) {",
        ),
        (
            "WebSearch",
            "if decision := h.checkSecurityAudit(c, reqLog, apiKey, subject, service.ContentModerationProtocolOpenAIChat, xai.DefaultTextModel, auditBody); decision != nil && !decision.AllowNextStage {",
        ),
        (
            "doGrokNativeWebSearch",
            'if upstreamModel == "" {',
        ),
        (
            "doGrokNativeWebSearch",
            "if !enforceGroupModelAccess(c, upstreamModel) {",
        ),
        (
            "extractGrokWebSearchSources",
            'if item.Get("type").String() == "web_search_call" {',
        ),
    ),
    # Official v0.1.177 keeps the same reviewed Vendor source Blob, so the
    # approval is copied exactly and remains bound to the new Vendor commit.
    (
        "073e92d17178a1ccdb0a27017f572f10c9c7ab62",
        "backend/internal/handler/gateway_web_search.go",
    ): (
        (
            "WebSearch",
            "if service.IsGroupModelBlockedError(err) {",
        ),
        (
            "WebSearch",
            "if decision := h.checkSecurityAudit(c, reqLog, apiKey, subject, service.ContentModerationProtocolOpenAIChat, xai.DefaultTextModel, auditBody); decision != nil && !decision.AllowNextStage {",
        ),
        (
            "doGrokNativeWebSearch",
            'if upstreamModel == "" {',
        ),
        (
            "doGrokNativeWebSearch",
            "if !enforceGroupModelAccess(c, upstreamModel) {",
        ),
        (
            "extractGrokWebSearchSources",
            'if item.Get("type").String() == "web_search_call" {',
        ),
    ),
    (
        "29009f0b2ea14edf3b11ae2564fb617ff91a03b4",
        "backend/internal/service/openai_gateway_scheduling.go",
    ): (
        ("isOpenAICompatibleAccountEligibleForRequest", "if modelAccessBlocksOpenAIAccount(ctx, account, requestedModel, requireCompact) {"),
        ("modelAccessBlocksOpenAIAccount", "if account == nil || groupmodelaccess.FromContext(ctx).Empty() {"),
        ("resolveOpenAIAccountModelForAccess", "if account == nil {"),
        ("resolveOpenAIAccountModelForAccess", "if requireCompact {"),
    ),
    (
        "93c32fa1a2450351561abc46156d2e28cb5f74ca",
        "backend/internal/service/openai_gateway_scheduling.go",
    ): (
        ("isOpenAICompatibleAccountEligibleForRequestBeforeProfit", "if modelAccessBlocksOpenAIAccount(ctx, account, requestedModel, requireCompact) {"),
        ("modelAccessBlocksOpenAIAccount", "if account == nil || groupmodelaccess.FromContext(ctx).Empty() {"),
        ("resolveOpenAIAccountModelForAccess", "if account == nil {"),
        ("resolveOpenAIAccountModelForAccess", "if requireCompact {"),
    ),
    (
        "073e92d17178a1ccdb0a27017f572f10c9c7ab62",
        "backend/internal/service/openai_gateway_scheduling.go",
    ): (
        ("isOpenAICompatibleAccountEligibleForRequestBeforeProfit", "if modelAccessBlocksOpenAIAccount(ctx, account, requestedModel, requireCompact) {"),
        ("modelAccessBlocksOpenAIAccount", "if account == nil || groupmodelaccess.FromContext(ctx).Empty() {"),
        ("resolveOpenAIAccountModelForAccess", "if account == nil {"),
        ("resolveOpenAIAccountModelForAccess", "if requireCompact {"),
    ),
}

# The reviewed v0.1.177 control statements remain the exact Custom delta on
# v0.1.178; copy them under the new Vendor identity without widening defaults.
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e0c48a19ed794a565e3858662520afe0a1f9f0ba",
    "backend/internal/handler/gateway_web_search.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "073e92d17178a1ccdb0a27017f572f10c9c7ab62",
    "backend/internal/handler/gateway_web_search.go",
)]
BASELINE_DELEGATE_VIEW_CONTROL[(
    "75f88be5f75c27771836b586f7de1503afa0e3bc",
    "backend/internal/handler/gateway_web_search.go",
)] = (
    (
        "WebSearch",
        "if decision := h.checkSecurityAudit(c, reqLog, apiKey, subject, service.ContentModerationProtocolOpenAIChat, xai.DefaultTextModel, auditBody); decision != nil && !decision.AllowNextStage {",
    ),
    (
        "WebSearch",
        "if service.IsGroupModelBlockedError(err) {",
    ),
    (
        "doGrokNativeWebSearch",
        'if upstreamModel == "" {',
    ),
    (
        "doGrokNativeWebSearch",
        "if !enforceGroupModelAccess(c, upstreamModel) {",
    ),
    (
        "extractGrokWebSearchSources",
        'if item.Get("type").String() == "web_search_call" {',
    ),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    "75f88be5f75c27771836b586f7de1503afa0e3bc",
    "backend/internal/handler/no_account_error.go",
)] = (
    ("classifyNoAccountErrorFromGin", "if c != nil {"),
    ("classifyNoAccountErrorFromGin", "if classification.LocalPolicyDenied {"),
    ("classifyNoAccountErrorFromGin", "} else if classification.ModelNotFound {"),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e0c48a19ed794a565e3858662520afe0a1f9f0ba",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "073e92d17178a1ccdb0a27017f572f10c9c7ab62",
    "backend/internal/service/openai_gateway_scheduling.go",
)]

# Group model blocklist bridges: exact reviewed deltas from vendor-0.1.173.
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/handler/openai_gateway_handler.go",
)] = tuple(
    call
    for call in _approved_call_deltas(
        ("Messages", {
            "bindGroupModelAccessChannelMapping": 1,
            "bindGroupModelAccessFallbackModel": 1,
        }),
        ("Responses", {"bindGroupModelAccessChannelMapping": 1}),
        ("ResponsesWebSocket", {
            "c.Request.WithContext": 1,
            "classifyOpenAICompatibleNoAccountErrorFromGin": 2,
            "closeOpenAIClientWS": 4,
            "service.CheckGroupModelAccess": 4,
            "service.CheckOpenAIAccountModelAccess": 1,
            "service.GroupModelBlockedModel": 1,
            "service.MarkOpsClientBusinessLimited": 5,
            "service.NewOpenAIWSClientCloseError": 3,
            "withGroupModelAccessChannelMapping": 2,
            "writeGroupModelBlockedWSError": 7,
        }),
        ("rejectIfCyberSessionBlocked", {
            "c.Request.Context": 1,
            "h.contentModerationService.CyberPolicyGroupInScope": 1,
        }),
        ("writeGroupModelBlockedWSError", {
            "cancel": 1,
            "conn.Write": 1,
            "context.Background": 1,
            "context.WithTimeout": 1,
            "fmt.Sprintf": 1,
            "json.Marshal": 1,
            "strings.TrimSpace": 1,
        }),
    )
)

BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/handler/admin/setting_handler_update.go",
)] = (
    ("UpdateSettings", "if err != nil {"),
)
_v0183_subscription_control = Counter(
    BASELINE_DELEGATE_VIEW_CONTROL.get(
        (
            "75f88be5f75c27771836b586f7de1503afa0e3bc",
            "backend/internal/handler/admin/subscription_handler.go",
        ),
        APPROVED_DELEGATE_VIEW_CONTROL[
            "backend/internal/handler/admin/subscription_handler.go"
        ],
    )
)
_v0183_subscription_control.subtract(
    [("BulkResetQuota", "if err != nil {")]
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/handler/admin/subscription_handler.go",
)] = tuple(_v0183_subscription_control.elements())
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/handler/gateway_web_search.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "75f88be5f75c27771836b586f7de1503afa0e3bc",
    "backend/internal/handler/gateway_web_search.go",
)]
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/handler/no_account_error.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "75f88be5f75c27771836b586f7de1503afa0e3bc",
    "backend/internal/handler/no_account_error.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/grok_audio.go",
)] = _approved_call_deltas(
    ("ForwardGrokVoice", {
        "String": 1,
        "account.GetMappedModel": 1,
        "enforceResolvedModelAccess": 1,
        "gjson.GetBytes": 1,
        "strings.TrimSpace": 2,
    }),
    ("ProxyGrokRealtime", {
        "account.GetMappedModel": 1,
        "enforceResolvedModelAccess": 1,
        "firstNonEmpty": 1,
        "strings.TrimSpace": 1,
    }),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = _approved_call_deltas(
    ("openAICompatibleAccountEligibilityFailureReasonBeforeProfit", {
        "modelAccessBlocksOpenAIAccount": 1,
    }),
    ("modelAccessBlocksOpenAIAccount", {
        "CheckOpenAIAccountModelAccess": 1,
        "Empty": 1,
        "groupmodelaccess.FromContext": 1,
    }),
    ("resolveOpenAIAccountModelForAccess", {
        "groupmodelaccess.FallbackModel": 1,
        "groupmodelaccess.RequestModel": 1,
        "normalizeOpenAIModelForUpstream": 1,
        "resolveOpenAICompactForwardModel": 1,
        "resolveOpenAIForwardModel": 1,
        "strings.TrimSpace": 1,
    }),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/payment_config_service.go",
)] = _approved_call_deltas(
    ("GetPaymentConfig", {
        "fmt.Errorf": 1,
        "paymentchannels.ParseChannelSettings": 1,
    }),
    ("UpdatePaymentConfig", {
        "err.Error": 1,
        "infraerrors.BadRequest": 1,
        "paymentchannels.SerializeChannelSettings": 1,
    }),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = (
    ("openAICompatibleAccountEligibilityFailureReasonBeforeProfit", "if modelAccessBlocksOpenAIAccount(ctx, account, requestedModel, requireCompact) {"),
    ("modelAccessBlocksOpenAIAccount", "if account == nil || groupmodelaccess.FromContext(ctx).Empty() {"),
    ("resolveOpenAIAccountModelForAccess", "if account == nil {"),
    ("resolveOpenAIAccountModelForAccess", "if requireCompact {"),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/payment_config_service.go",
)] = (
    ("GetPaymentConfig", "if err != nil {"),
    ("UpdatePaymentConfig", "if req.ChannelSettings != nil {"),
    ("UpdatePaymentConfig", "if err != nil {"),
)

# Official v0.1.184 keeps these reviewed Vendor source Blobs unchanged from
# v0.1.183. Copy only their exact baseline-bound Custom deltas; paths whose
# official source changed are reviewed and registered separately below.
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/gateway_web_search.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/handler/gateway_web_search.go",
)]
# Official v0.1.185 keeps the reviewed Grok search source unchanged; bind the
# same exact Custom control-flow delta to the new Vendor identity.
BASELINE_DELEGATE_VIEW_CONTROL[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/handler/gateway_web_search.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/gateway_web_search.go",
)]
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/no_account_error.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/handler/no_account_error.go",
)]
BASELINE_DELEGATE_VIEW_CONTROL[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/handler/no_account_error.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/no_account_error.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/grok_audio.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/grok_audio.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/service/grok_audio.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/grok_audio.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/openai_gateway_scheduling.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/openai_gateway_scheduling.go",
)]
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/openai_gateway_scheduling.go",
)]
BASELINE_DELEGATE_VIEW_CONTROL[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/service/openai_gateway_scheduling.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/openai_gateway_scheduling.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/payment_config_service.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/payment_config_service.go",
)]
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/payment_config_service.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e8cb019fabf8b55199436229044cbf9aa7a82564",
    "backend/internal/service/payment_config_service.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/service/payment_config_service.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/payment_config_service.go",
)]
BASELINE_DELEGATE_VIEW_CONTROL[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/service/payment_config_service.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/service/payment_config_service.go",
)]

APPROVED_NEW_BRIDGE_FUNCTIONS.update({
    "backend/internal/handler/batch_image_handler.go": frozenset({}),
    "backend/internal/handler/gateway_handler.go": frozenset({
        "handleStreamingAwareErrorWithCode",
        "errorResponseWithCode",
        "modelListingSource",
        "writeAllowlistedModelsList",
    }),
    "backend/internal/handler/gateway_handler_chat_completions.go": frozenset({}),
    "backend/internal/handler/gateway_handler_responses.go": frozenset({}),
    "backend/internal/handler/gateway_helper.go": frozenset({
        "bindGroupModelAccessChannelMapping",
        "bindGroupModelAccessFallbackModel",
        "enforceGroupModelAccess",
        "withGroupModelAccessChannelMapping",
    }),
    "backend/internal/handler/gemini_v1beta_handler.go": frozenset({
        "customGeminiModelsList",
        "filterUpstreamGeminiModelsBody",
    }),
    "backend/internal/handler/gateway_web_search.go": frozenset({}),
    "backend/internal/handler/image_task_handler.go": frozenset({
        "refreshGroupModelAccessBeforeRun",
    }),
    "backend/internal/handler/no_account_error.go": frozenset({}),
    "backend/internal/handler/openai_alpha_search.go": frozenset({}),
    "backend/internal/handler/openai_chat_completions.go": frozenset({}),
    "backend/internal/handler/openai_codex_models_handler.go": frozenset({
        "writeCodexModelsManifestResponse",
    }),
    "backend/internal/handler/openai_embeddings.go": frozenset({}),
    "backend/internal/handler/openai_gateway_count_tokens.go": frozenset({}),
    "backend/internal/handler/openai_gateway_handler.go": frozenset({
        "blockedModelAllowlistCandidate",
        "writeGroupModelBlockedWSError",
        "advanceOpenAIWSCyberBlockState",
        "openAIChannelForwardModel",
        "clearCyberPolicyAttemptState",
        "validCodexAutomationHeartbeat",
    }),
    "backend/internal/handler/openai_images.go": frozenset({}),
    "backend/internal/handler/openai_live.go": frozenset({}),
    "backend/internal/server/middleware/api_key_auth.go": frozenset({}),
    "backend/internal/server/middleware/api_key_auth_google.go": frozenset({}),
    "backend/internal/server/routes/gateway.go": frozenset({
        "compositeMappedModelBlocked",
        "compositeRequestModelFromBody",
    }),
    "backend/internal/service/admin_group.go": frozenset({"checkGroupMinimumBalanceForUser"}),
    "backend/internal/service/antigravity_gateway_claude.go": frozenset({}),
    "backend/internal/service/antigravity_gateway_compat.go": frozenset({}),
    "backend/internal/service/antigravity_gateway_gemini.go": frozenset({}),
    "backend/internal/service/antigravity_gateway_upstream.go": frozenset({}),
    "backend/internal/service/batch_image_public.go": frozenset({}),
    "backend/internal/service/gateway_bedrock.go": frozenset({}),
    "backend/internal/service/gateway_count_tokens.go": frozenset({}),
    "backend/internal/service/gateway_forward.go": frozenset({}),
    "backend/internal/service/gateway_forward_as_chat_completions.go": frozenset({}),
    "backend/internal/service/gateway_forward_as_responses.go": frozenset({}),
    "backend/internal/service/gateway_model_availability.go": frozenset({
        "FilterGeminiModelsResponse",
        "FilterModelsByGroupAccess",
    }),
    "backend/internal/service/gateway_scheduling.go": frozenset({
        "modelAccessBlocksGatewayAccount",
        "resolveGatewayAccountModelForAccess",
    }),
    "backend/internal/service/gemini_chat_completions_compat_service.go": frozenset({}),
    "backend/internal/service/gemini_messages_compat_service.go": frozenset({}),
    "backend/internal/service/grok_audio.go": frozenset({}),
    "backend/internal/service/grok_media.go": frozenset({}),
    "backend/internal/service/group_models_list.go": frozenset({
        "BlocksModel",
        "CustomModelsListEnabled",
        "normalizeGroupModelsListConfig",
    }),
    "backend/internal/service/openai_alpha_search.go": frozenset({}),
    "backend/internal/service/openai_embeddings.go": frozenset({}),
    "backend/internal/service/openai_gateway_chat_completions.go": frozenset({}),
    "backend/internal/service/openai_gateway_chat_completions_raw.go": frozenset({}),
    "backend/internal/service/openai_gateway_count_tokens.go": frozenset({}),
    "backend/internal/service/openai_gateway_forward.go": frozenset({}),
    "backend/internal/service/openai_gateway_grok.go": frozenset({}),
    "backend/internal/service/openai_gateway_messages.go": frozenset({}),
    "backend/internal/service/openai_gateway_messages_chat_fallback.go": frozenset({}),
    "backend/internal/service/openai_gateway_model_availability.go": frozenset({}),
    "backend/internal/service/openai_gateway_scheduling.go": frozenset({
        "modelAccessBlocksOpenAIAccount",
        "resolveOpenAIAccountModelForAccess",
    }),
    "backend/internal/service/openai_images.go": frozenset({}),
    "backend/internal/service/openai_images_responses.go": frozenset({}),
    "backend/internal/service/openai_live.go": frozenset({
        "liveRequestModel",
    }),
    "frontend/src/views/admin/GroupsView.vue": frozenset({
        "authStore",
        "buildModelAllowlistConfig",
        "moveCreateModelsListItem",
        "moveEditModelsListItem",
        "modelsListEndpoint",
    }),
    "frontend/src/views/admin/groupModelAllowlist.ts": frozenset({
        "invertModelsListSelection",
        "moveModelAllowlistItem",
        "selectAllModelsListItems",
        "setModelAllowlistCandidates",
        "toggleModelAllowlistItem",
        "toggleModelsListItem",
    }),
})

# Functions that are present in the official upgrade candidate but not in the
# trusted Custom main tree. Keep these separate from the long-lived contract
# snapshots so unit tests and non-upgrade validation retain their exact scope.
APPROVED_UPGRADE_NEW_BRIDGE_FUNCTIONS: dict[str, frozenset[str]] = {
    "backend/internal/handler/gemini_v1beta_handler.go": frozenset({
        "appendUpstreamGeminiModels",
        "mergeGeminiModelLists",
    }),
    "backend/internal/service/admin_group.go": frozenset({
        "DeleteGroupIfEmpty",
        "validateSimpleModeGroupAccess",
    }),
    "backend/internal/handler/admin/subscription_handler.go": frozenset({
        "BulkAction",
    }),
    "backend/internal/service/idempotency.go": frozenset({
        "renewProcessingLease",
    }),
    "frontend/src/views/admin/SubscriptionsView.vue": frozenset({
        "bulkTargets",
        "handleBulkCompleted",
        "handleSelectedKeysUpdate",
        "openBulkAction",
        "resetAssignUsers",
    }),
    "frontend/src/views/user/KeysView.vue": frozenset({
        "handleBulkUpdated",
        "handleSelectionChange",
        "selectCreateProvider",
    }),
}

APPROVED_DELEGATE_VIEW_CALL_DELTAS.update({
    "backend/internal/handler/batch_image_handler.go": _approved_call_deltas(
        ("batchImageError", {
            "c.JSON": 1,
            "service.GroupModelBlockedModel": 1,
            "service.IsGroupModelBlockedError": 1,
            "service.MarkOpsClientBusinessLimited": 1,
        }),
    ),
    "backend/internal/handler/gateway_handler.go": _approved_call_deltas(
        ("AntigravityModels", {
            "apiKey.Group.CustomModelsListEnabled": 1,
            "append": 2,
            "c.Request.Context": 1,
            "filterModelsByCustomList": 1,
            "h.gatewayService.FilterModelsByGroupAccess": 1,
            "middleware2.GetAPIKeyFromContext": 1,
        }),
        ("Messages", {
            "bindGroupModelAccessChannelMapping": 1,
            "c.Request.Context": 2,
            "c.Request.WithContext": 2,
            "service.ContextWithSelectionGroupModelAccess": 2,
        }),
        ("Models", {
            "c.Request.Context": 1,
            "defaultModelIDsForPlatform": 2,
            "filterBlocked": 9,
            "h.gatewayService.FilterModelsByGroupAccess": 1,
            "openai.DefaultModelIDs": 1,
            "writeModelsList": 2,
            "writeOpenAIModelsList": 1,
        }),
        ("billingErrorDetails", {
            "pkgerrors.Message": 1,
            "pkgerrors.Reason": 1,
        }),
        ("errorResponse", {
            "h.errorResponseWithCode": 1,
        }),
        ("handleConcurrencyError", {
            "h.handleStreamingAwareErrorWithCode": 1,
        }),
        ("handleStreamingAwareError", {
            "h.handleStreamingAwareErrorWithCode": 1,
        }),
    ),
    "backend/internal/handler/gateway_handler_chat_completions.go": _approved_call_deltas(
        ("ChatCompletions", {
            "bindGroupModelAccessChannelMapping": 1,
            "c.Request.Context": 1,
            "c.Request.WithContext": 1,
            "service.ContextWithSelectionGroupModelAccess": 1,
        }),
    ),
    "backend/internal/handler/gateway_handler_responses.go": _approved_call_deltas(
        ("Responses", {
            "bindGroupModelAccessChannelMapping": 1,
            "c.Request.Context": 1,
            "c.Request.WithContext": 1,
            "service.ContextWithSelectionGroupModelAccess": 1,
        }),
    ),
    "backend/internal/handler/gateway_helper.go": _approved_call_deltas(
        ("bindGroupModelAccessChannelMapping", {
            "c.Request.Context": 1,
            "c.Request.WithContext": 1,
            "enforceGroupModelAccess": 1,
            "withGroupModelAccessChannelMapping": 1,
        }),
        ("enforceGroupModelAccess", {
            "c.Request.Context": 1,
            "groupmodelaccess.WriteBlockedResponse": 1,
            "service.CheckGroupModelAccess": 1,
            "service.MarkOpsClientBusinessLimited": 1,
        }),
        ("bindGroupModelAccessFallbackModel", {
            "c.Request.Context": 1,
            "c.Request.WithContext": 1,
            "groupmodelaccess.WithFallbackModel": 1,
            "strings.TrimSpace": 1,
        }),
        ("withGroupModelAccessChannelMapping", {
            "groupmodelaccess.WithRequestModel": 1,
            "strings.TrimSpace": 1,
        }),
    ),
    "backend/internal/handler/gemini_v1beta_handler.go": _approved_call_deltas(
        ("GeminiV1BetaListModels", {
            "apiKey.Group.CustomModelsListEnabled": 2,
            "c.Data": 1,
            "c.Request.Context": 2,
            "customGeminiModelsList": 1,
            "filterAndWriteModels": 3,
            "googleError": 3,
            "h.gatewayService.FilterGeminiModelsResponse": 2,
            "json.Marshal": 1,
        }),
        ("GeminiV1BetaModels", {
            "bindGroupModelAccessChannelMapping": 1,
            "c.Request.Context": 1,
            "c.Request.WithContext": 1,
            "service.ContextWithSelectionGroupModelAccess": 1,
        }),
        ("GeminiV1BetaGetModel", {
            "enforceGroupModelAccess": 1,
        }),
    ),
    "backend/internal/handler/gateway_web_search.go": _approved_call_deltas(
        ("WebSearch", {"service.IsGroupModelBlockedError": 1}),
        ("doGrokNativeWebSearch", {
            "account.GetMappedModel": 1,
            "enforceGroupModelAccess": 1,
            "strings.TrimSpace": 1,
        }),
        ("doGrokNativeXSearch", {
            "account.GetMappedModel": 1,
            "enforceGroupModelAccess": 1,
            "strings.TrimSpace": 1,
            "xai.ResolveDefaultTextModel": 1,
        }),
    ),
    "backend/internal/handler/image_task_handler.go": _approved_call_deltas(
        ("refreshGroupModelAccessBeforeRun", {
            "h.failTask": 4,
            "h.openAI.apiKeyService.GetByID": 1,
            "imageTaskErrorPayload": 3,
            "json.Marshal": 1,
            "middleware2.GetAPIKeyFromContext": 1,
            "service.BindGroupModelAccessRequest": 1,
            "service.IsGroupModelBlockedError": 1,
            "string": 1,
            "strings.TrimSpace": 1,
            "taskCtx.Request.Context": 1,
            "taskCtx.Set": 1,
        }),
        ("run", {
            "h.refreshGroupModelAccessBeforeRun": 1,
        }),
    ),
    "backend/internal/handler/no_account_error.go": _approved_call_deltas(
        ("classifyNoAccountErrorFromGin", {
            "service.MarkOpsClientBusinessLimited": 1,
        }),
    ),
    "backend/internal/handler/openai_alpha_search.go": _approved_call_deltas(
        ("AlphaSearch", {
            "bindGroupModelAccessChannelMapping": 1,
        }),
    ),
    "backend/internal/handler/openai_chat_completions.go": _approved_call_deltas(
        ("ChatCompletions", {
            "bindGroupModelAccessChannelMapping": 1,
        }),
    ),
    "backend/internal/handler/openai_codex_models_handler.go": _approved_call_deltas(
        ("CodexModels", {
            "apiKey.Group.CustomModelsListEnabled": 2,
            "c.Header": 1,
            "c.Request.Context": 1,
            "h.errorResponse": 1,
            "service.FilterCodexModelsManifest": 1,
        }),
    ),
    "backend/internal/handler/openai_embeddings.go": _approved_call_deltas(
        ("Embeddings", {
            "bindGroupModelAccessChannelMapping": 1,
        }),
    ),
    "backend/internal/handler/openai_gateway_count_tokens.go": _approved_call_deltas(
        ("CountTokens", {
            "bindGroupModelAccessChannelMapping": 1,
            "bindGroupModelAccessFallbackModel": 1,
        }),
    ),
    "backend/internal/handler/openai_gateway_handler.go": _approved_call_deltas(
        ("Messages", {
            "bindGroupModelAccessChannelMapping": 1,
            "bindGroupModelAccessFallbackModel": 1,
        }),
        ("Responses", {
            "bindGroupModelAccessChannelMapping": 1,
        }),
        ("ResponsesWebSocket", {
            "c.Request.WithContext": 1,
            "classifyOpenAICompatibleNoAccountErrorFromGin": 2,
            "closeOpenAIClientWS": 4,
            "service.CheckGroupModelAccess": 4,
            "service.CheckOpenAIAccountModelAccess": 1,
            "service.GroupModelBlockedModel": 1,
            "service.MarkOpsClientBusinessLimited": 5,
            "service.NewOpenAIWSClientCloseError": 3,
            "withGroupModelAccessChannelMapping": 2,
            "writeGroupModelBlockedWSError": 7,
        }),
        ("recordCyberPolicyIfMarked", {
            "c.Request.Context": 1,
            "cmSvc.CyberPolicyGroupInScope": 1,
        }),
        ("rejectIfCyberSessionBlocked", {
            "c.Request.Context": 1,
            "h.contentModerationService.CyberPolicyGroupInScope": 1,
        }),
        ("writeGroupModelBlockedWSError", {
            "cancel": 1,
            "conn.Write": 1,
            "context.Background": 1,
            "context.WithTimeout": 1,
            "fmt.Sprintf": 1,
            "json.Marshal": 1,
            "strings.TrimSpace": 1,
        }),
        ("acquireOpenAIAccountSlot", {
            "h.handleStreamingAwareErrorWithCode": 1,
        }),
        ("clearCyberPolicyTurnState", {
            "clearCyberPolicyAttemptState": 1,
        }),
        ("handleConcurrencyError", {
            "h.handleStreamingAwareErrorWithCode": 1,
        }),
        ("isCodexAutomationCandidate", {
            "validCodexAutomationHeartbeat": 1,
        }),
        ("normalizeCodexCallOutputBootstrap", {
            "stringField": 2,
            "strings.TrimSpace": 4,
        }),
    ),
    "backend/internal/handler/openai_images.go": _approved_call_deltas(
        ("Images", {
            "bindGroupModelAccessChannelMapping": 1,
        }),
    ),
    "backend/internal/handler/openai_live.go": _approved_call_deltas(
        ("Live", {
            "String": 1,
            "classifyNoAccountErrorFromGin": 1,
            "errors.Is": 1,
            "gjson.GetBytes": 1,
            "h.errorResponse": 2,
            "service.GroupModelBlockedModel": 1,
            "service.IsGroupModelBlockedError": 1,
            "service.MarkOpsClientBusinessLimited": 1,
            "strings.TrimSpace": 1,
        }),
    ),
    "backend/internal/server/middleware/api_key_auth.go": _approved_call_deltas(
        ("apiKeyAuthWithSubscription", {
            "bindAndEnforceGroupModelAccess": 2,
        }),
    ),
    "backend/internal/server/middleware/api_key_auth_google.go": _approved_call_deltas(
        ("APIKeyAuthWithSubscriptionGoogle", {
            "bindAndEnforceGroupModelAccess": 2,
        }),
    ),
    "backend/internal/server/routes/gateway.go": _approved_call_deltas(
        ("compositeGeminiTargetPlatformMiddleware", {
            "compositeMappedModelBlocked": 1,
        }),
        ("compositeMappedModelBlocked", {
            "c.Request.Context": 1,
            "groupmodelaccess.WriteBlockedResponse": 1,
            "service.CheckGroupModelAccess": 1,
            "service.MarkOpsClientBusinessLimited": 1,
        }),
        ("compositeTargetPlatformMiddleware", {
            "compositeMappedModelBlocked": 1,
        }),
    ),
    "backend/internal/service/admin_group.go": _approved_call_deltas(
        ("AdminUpdateAPIKeyGroupID", {
            "fmt.Errorf": 1,
            "s.apiKeyRepo.Update": 1,
            "s.authCacheInvalidator.InvalidateAuthCacheByKey": 1,
            "s.checkGroupMinimumBalanceForUser": 1,
        }),
        ("CreateGroup", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "math.IsInf": 1,
            "math.IsNaN": 1,
        }),
        ("defaultModelsListCandidateIDs", {
            "DefaultOpenCodeGoModelIDs": 1,
        }),
        ("GetGroupModelsListCandidates", {
            "addCandidate": 11,
            "containsInt64": 1,
            "normalizeOpenAIMessagesDispatchModelConfig": 1,
            "s.channelRepo.ListAll": 1,
            "s.compositeRouteRepo.ListByGroup": 1,
        }),
        ("ReplaceUserGroup", {
            "s.checkGroupMinimumBalanceForUser": 1,
        }),
        ("UpdateGroup", {
            "err.Error": 1,
            "infraerrors.BadRequest": 1,
            "math.IsInf": 1,
            "math.IsNaN": 1,
        }),
        ("checkGroupMinimumBalanceForUser", {
            "groupaccess.CheckMinimumBalance": 1,
            "infraerrors.InternalServer": 1,
            "s.userRepo.GetByID": 1,
        }),
    ),
    "backend/internal/service/antigravity_gateway_claude.go": _approved_call_deltas(
        ("Forward", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/antigravity_gateway_compat.go": _approved_call_deltas(
        ("prepareAntigravityCompatCall", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/antigravity_gateway_gemini.go": _approved_call_deltas(
        ("ForwardGemini", {
            "enforceResolvedModelAccess": 2,
        }),
    ),
    "backend/internal/service/antigravity_gateway_upstream.go": _approved_call_deltas(
        ("ForwardUpstream", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/batch_image_public.go": _approved_call_deltas(
        ("ListModels", {
            "WithCurrentGroupModelAccess": 1,
            "modelAccessBlocksGatewayAccount": 1,
        }),
        ("Submit", {
            "CheckGroupModelAccess": 2,
            "ErrBillingServiceUnavailable.WithCause": 1,
            "WithCurrentGroupModelAccess": 2,
            "enforceResolvedModelAccess": 1,
            "groupaccess.CheckMinimumBalance": 1,
            "hbCancel": 1,
            "policyErr.Error": 1,
            "resolveGatewayAccountModelForAccess": 1,
            "s.Repo.RecordBatchImageJobSubmitFailure": 1,
            "s.UserRepo.GetByID": 1,
            "s.ensureGroupAllowsBatchImage": 1,
            "s.hidePreUpstreamSubmitFailure": 1,
            "s.releaseFailedSubmitHold": 1,
            "sanitizeBatchImagePublicMessage": 1,
        }),
        ("selectProviderAndAccount", {
            "CheckGatewayAccountModelAccess": 1,
        }),
    ),
    "backend/internal/service/gateway_bedrock.go": _approved_call_deltas(
        ("forwardBedrock", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/gateway_count_tokens.go": _approved_call_deltas(
        ("ForwardCountTokens", {
            "enforceResolvedModelAccess": 1,
            "resolveGatewayAccountModelForAccess": 1,
        }),
    ),
    "backend/internal/service/gateway_forward.go": _approved_call_deltas(
        ("Forward", {
            "enforceResolvedModelAccess": 1,
            "resolveGatewayAccountModelForAccess": 1,
        }),
    ),
    "backend/internal/service/gateway_forward_as_chat_completions.go": _approved_call_deltas(
        ("ForwardAsChatCompletions", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/gateway_forward_as_responses.go": _approved_call_deltas(
        ("ForwardAsResponses", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/gateway_model_availability.go": _approved_call_deltas(
        ("DiagnoseModelAvailabilityForPlatform", {
            "groupmodelaccess.WithPolicy": 1,
            "modelAccessBlocksGatewayAccount": 1,
            "s.isModelSupportedByAccountWithContext": 1,
        }),
        ("FilterGeminiModelsResponse", {
            "append": 3,
            "json.Marshal": 2,
            "json.Unmarshal": 4,
            "s.FilterModelsByGroupAccess": 1,
            "strings.TrimPrefix": 4,
            "strings.TrimSpace": 5,
        }),
        ("FilterModelsByGroupAccess", {
            "append": 1,
            "group.ResolveMessagesDispatchModel": 1,
            "groupmodelaccess.FromContext": 1,
            "groupmodelaccess.WithFallbackModel": 1,
            "groupmodelaccess.WithRequestModel": 2,
            "policy.Blocks": 1,
            "policy.Empty": 1,
            "s.DiagnoseModelAvailabilityForPlatform": 1,
            "s.ResolveChannelMappingAndRestrict": 1,
            "s.resolveCompositeRouteDecision": 1,
            "s.resolveGroupByID": 1,
            "strings.TrimSpace": 1,
        }),
    ),
    "backend/internal/service/gateway_scheduling.go": _approved_call_deltas(
        ("isModelSupportedByAccountWithContext", {
            "modelAccessBlocksGatewayAccount": 1,
        }),
        ("modelAccessBlocksGatewayAccount", {
            "Empty": 1,
            "groupmodelaccess.BlocksContext": 1,
            "groupmodelaccess.FromContext": 1,
            "resolveGatewayAccountModelForAccess": 1,
        }),
        ("newSelectionResult", {
            "attachSelectionGroupModelAccess": 1,
        }),
        ("resolveGatewayAccountModelForAccess", {
            "ResolveBedrockModelID": 1,
            "ThinkingEnabledFromContext": 1,
            "account.GetMappedModel": 1,
            "account.IsBedrock": 1,
            "account.IsOpenAICompatible": 1,
            "account.ResolveMappedModel": 1,
            "applyThinkingModelSuffix": 1,
            "claude.NormalizeModelID": 2,
            "groupmodelaccess.RequestModel": 1,
            "mapAntigravityModel": 1,
            "normalizeVertexAnthropicModelID": 1,
            "resolveOpenAIAccountModelForAccess": 1,
            "strings.TrimSpace": 1,
        }),
        ("withGroupContext", {
            "groupmodelaccess.WithAdditionalModels": 1,
        }),
    ),
    "backend/internal/service/gemini_chat_completions_compat_service.go": _approved_call_deltas(
        ("forwardClaudeBodyAsChatCompletions", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/gemini_messages_compat_service.go": _approved_call_deltas(
        ("Forward", {
            "enforceResolvedModelAccess": 1,
        }),
        ("ForwardNative", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/grok_audio.go": _approved_call_deltas(
        ("ForwardGrokVoice", {
            "String": 1,
            "account.GetMappedModel": 1,
            "enforceResolvedModelAccess": 1,
            "gjson.GetBytes": 1,
            "strings.TrimSpace": 2,
        }),
        ("ProxyGrokRealtime", {
            "account.GetMappedModel": 1,
            "enforceResolvedModelAccess": 1,
            "strings.TrimSpace": 1,
        }),
    ),
    "backend/internal/service/grok_media.go": _approved_call_deltas(
        ("ForwardGrokMedia", {
            "endpoint.RequiresRequestBody": 1,
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/group_models_list.go": _approved_call_deltas(
        ("<top-level>", {
            "import": 1,
        }),
        ("BlocksModel", {
            "groupmodelaccess.Blocks": 1,
        }),
        ("normalizeGroupModelsListConfig", {
            "groupmodelaccess.Normalize": 1,
        }),
    ),
    "backend/internal/service/openai_alpha_search.go": _approved_call_deltas(
        ("ForwardAlphaSearch", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/openai_embeddings.go": _approved_call_deltas(
        ("ForwardEmbeddings", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/openai_gateway_chat_completions.go": _approved_call_deltas(
        ("ForwardAsChatCompletions", {
            "enforceResolvedModelAccess": 1,
        }),
        ("forwardAsChatCompletions", {
            "err.Error": 2,
            "writeChatCompletionsError": 2,
        }),
    ),
    "backend/internal/service/openai_gateway_chat_completions_raw.go": _approved_call_deltas(
        ("forwardAsRawChatCompletions", {
            "err.Error": 3,
            "enforceResolvedModelAccess": 1,
            "writeChatCompletionsError": 3,
        }),
    ),
    "backend/internal/service/openai_gateway_count_tokens.go": _approved_call_deltas(
        ("ForwardCountTokensAsAnthropic", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/openai_gateway_forward.go": _approved_call_deltas(
        ("Forward", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/openai_gateway_grok.go": _approved_call_deltas(
        ("forwardGrokResponses", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/openai_gateway_messages.go": _approved_call_deltas(
        ("ForwardAsAnthropic", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/openai_gateway_messages_chat_fallback.go": _approved_call_deltas(
        ("forwardAnthropicViaRawChatCompletions", {
            "err.Error": 3,
            "enforceResolvedModelAccess": 1,
            "writeAnthropicError": 3,
        }),
    ),
    "backend/internal/service/openai_gateway_model_availability.go": _approved_call_deltas(
        ("DiagnoseModelAvailabilityForPlatform", {
            "modelAccessBlocksOpenAIAccount": 1,
        }),
    ),
    "backend/internal/service/openai_gateway_scheduling.go": _approved_call_deltas(
        ("isOpenAICompatibleAccountEligibleForRequestBeforeProfit", {
            "modelAccessBlocksOpenAIAccount": 1,
        }),
        ("modelAccessBlocksOpenAIAccount", {
            "CheckOpenAIAccountModelAccess": 1,
            "Empty": 1,
            "groupmodelaccess.FromContext": 1,
        }),
        ("resolveOpenAIAccountModelForAccess", {
            "groupmodelaccess.FallbackModel": 1,
            "groupmodelaccess.RequestModel": 1,
            "normalizeOpenAIModelForUpstream": 1,
            "resolveOpenAICompactForwardModel": 1,
            "resolveOpenAIForwardModel": 1,
            "strings.TrimSpace": 1,
        }),
        ("resolveOpenAIAccountUpstreamModelForRequest", {
            "normalizeOpenAIModelForUpstream": 1,
        }),
    ),
    "backend/internal/service/openai_images.go": _approved_call_deltas(
        ("forwardOpenAIImagesAPIKey", {
            "enforceResolvedModelAccess": 1,
        }),
    ),
    "backend/internal/service/openai_images_responses.go": _approved_call_deltas(
        ("forwardOpenAIImagesOAuth", {
            "SetOpsUpstreamModel": 1,
            "account.GetMappedModel": 1,
            "beginUpstreamResponseModelObservation": 1,
            "buildOpenAIImagesOAuthPayload": 1,
            "isOpenAIImagesForceResponses": 1,
            "isOpenAIImagesMainModelError": 1,
            "observedUpstreamResponseModel": 2,
            "observedUpstreamResponseModelConflict": 2,
            "s.forwardOpenAIImagesOAuth": 1,
            "s.handleCodexDirectImagesNonStreamingResponse": 1,
            "s.handleOpenAIImagesErrorResponse": 1,
            "s.handleOpenAIImagesStreamingResponse": 1,
            "upstreamReq.Header.Del": 1,
            "upstreamReq.Header.Set": 2,
            "url.Parse": 1,
            "usesCodexDirectImages": 1,
            "validateOpenAIImagesModel": 1,
            "withOpenAIImagesForceResponses": 1,
            "enforceResolvedModelAccess": 1,
        }),
        ("handleOpenAIImagesErrorResponse", {
            "isOpenAIImagesMainModelError": 1,
        }),
        ("handleOpenAIImagesOAuthResponseError", {
            "isOpenAIImagesMainModelError": 1,
            "openAIImagesUpstreamErrorResponseBody": 1,
            "writeOpenAIImagesUpstreamErrorResponse": 1,
        }),
        ("openAIImagesToolUsageFromGJSON", {"min": 1}),
    ),
    "backend/internal/service/openai_live.go": _approved_call_deltas(
        ("CreateLiveCall", {
            "CheckGroupModelAccess": 1,
            "CheckOpenAIAccountModelAccess": 1,
            "liveRequestModel": 1,
            "selection.ReleaseFunc": 1,
        }),
        ("createUpstreamLiveCall", {
            "String": 1,
            "enforceResolvedModelAccess": 1,
            "gjson.GetBytes": 1,
            "liveRequestModel": 1,
            "resolveOpenAIAccountModelForAccess": 1,
            "s.ReplaceModelInBody": 1,
            "strings.TrimSpace": 1,
        }),
        ("liveRequestModel", {
            "String": 1,
            "gjson.GetBytes": 1,
            "strings.TrimSpace": 1,
        }),
    ),
    "frontend/src/views/admin/GroupsView.vue": _approved_call_deltas(
        ("<top-level>", {
            "blockAllModelsListItems": 2,
            "invertModelsBlocklistSelection": 2,
            "minimumBalanceFormValue": 2,
            "modelsListEndpoint": 4,
            "ref": 2,
            "toggleModelsBlocklistItem": 2,
        }),
        ("closeCreateModal", {
            "minimumBalanceFormValue": 1,
        }),
        ("closeEditModal", {
            "minimumBalanceFormValue": 1,
        }),
        ("handleCreateGroup", {
            "appStore.showError": 1,
            "normalizeMinimumBalanceFormValue": 1,
            "t": 1,
        }),
        ("handleEdit", {
            "minimumBalanceFormValue": 1,
        }),
        ("handleUpdateGroup", {
            "appStore.showError": 1,
            "normalizeMinimumBalanceFormValue": 1,
            "t": 1,
        }),
    ),
    "frontend/src/views/admin/groupModelAllowlist.ts": _approved_call_deltas(
        ("<top-level>", {
            "blockedModels.has": 1,
            "blockedModelsForCandidates": 1,
            "buildBlockedModelsPayload": 1,
            "includeSavedBlockedModels": 1,
            "normalizeBlockedModels": 1,
        }),
    ),
    "frontend/src/views/admin/groupsModelsList.ts": _approved_call_deltas(
        ("<top-level>", {
            "blockedModels.has": 1,
            "blockedModelsForCandidates": 1,
            "buildBlockedModelsPayload": 1,
            "includeSavedBlockedModels": 1,
            "normalizeBlockedModels": 1,
        }),
    ),
})

# v0.2.16 adds the official explicit-cache context read inside the Gemini
# native request bridge. The upgrade candidate also retains the Custom
# selection-access context, so this exact Vendor baseline has two
# c.Request.Context calls in GeminiV1BetaModels.
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "01842576b3d5c1e2545b5a99ad555d36e28ed306",
    "backend/internal/handler/gemini_v1beta_handler.go",
)] = APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "backend/internal/handler/gemini_v1beta_handler.go"
] + (("GeminiV1BetaModels", "c.Request.Context"),)

_v0216_raw_chat_calls = Counter(
    (
        "forwardAsRawChatCompletionsWithStartTime" if function_name == "forwardAsRawChatCompletions" else function_name,
        call,
    )
    for function_name, call in APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/openai_gateway_chat_completions_raw.go"
    ]
)
_v0216_raw_chat_calls.update(
    {
        ("forwardAsRawChatCompletionsWithStartTime", "err.Error"): 2,
        ("forwardAsRawChatCompletionsWithStartTime", "writeChatCompletionsError"): 5,
    }
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "01842576b3d5c1e2545b5a99ad555d36e28ed306",
    "backend/internal/service/openai_gateway_chat_completions_raw.go",
)] = tuple(_v0216_raw_chat_calls.elements())

_v0184_codex_models_calls = Counter(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/openai_codex_models_handler.go"
    ]
)
_v0184_codex_models_calls.subtract((
    ("CodexModels", "apiKey.Group.CustomModelsListEnabled"),
    ("CodexModels", "apiKey.Group.CustomModelsListEnabled"),
    ("CodexModels", "c.Header"),
))
_v0184_codex_models_calls.update((
    ("CodexModels", "c.Request.Context"),
    ("CodexModels", "h.errorResponse"),
    ("CodexModels", "service.FilterCodexModelsManifest"),
))
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/openai_codex_models_handler.go",
)] = tuple(_v0184_codex_models_calls.elements())
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/handler/openai_codex_models_handler.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/openai_codex_models_handler.go",
)]

_v0184_openai_gateway_calls = Counter(
    BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
        "e8cb019fabf8b55199436229044cbf9aa7a82564",
        "backend/internal/handler/openai_gateway_handler.go",
    )]
)
_v0184_openai_gateway_calls.subtract((
    ("recordCyberPolicyIfMarked", "c.Request.Context"),
    ("recordCyberPolicyIfMarked", "cmSvc.CyberPolicyGroupInScope"),
))
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/openai_gateway_handler.go",
)] = tuple(_v0184_openai_gateway_calls.elements())
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/handler/openai_gateway_handler.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/openai_gateway_handler.go",
)]

APPROVED_DELEGATE_VIEW_CONTROL.update({
    "backend/internal/handler/batch_image_handler.go": (
        ("batchImageError", "if service.IsGroupModelBlockedError(err) {"),
    ),
    "backend/internal/handler/gateway_handler.go": (
        ("Messages", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
        ("AntigravityModels", "for _, model := range models {"),
        ("AntigravityModels", "if apiKey != nil && apiKey.Group != nil {"),
        ("AntigravityModels", "if apiKey.Group.CustomModelsListEnabled() {"),
        ("AntigravityModels", "for _, id := range ids {"),
        ("AntigravityModels", "for _, model := range models {"),
        ("AntigravityModels", "if _, ok := allowed[model.ID]; ok {"),
        ("errorResponse", "if status == http.StatusNotFound && errType == \"model_not_found\" {"),
        ("errorResponseWithCode", "if code != \"\" {"),
        ("handleStreamingAwareErrorWithCode", "if code != \"\" {"),
        ("handleStreamingAwareErrorWithCode", "if writeResponsesFailedSSE(c, errType, code, message) {"),
        ("billingErrorDetails", "if pkgerrors.Reason(err) == groupaccess.MinimumBalanceNotMetReason {"),
    ),
    "backend/internal/handler/gateway_handler_chat_completions.go": (
        ("ChatCompletions", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
        ("chatCompletionsErrorResponse", "if status == http.StatusNotFound && errType == \"model_not_found\" {"),
    ),
    "backend/internal/handler/gateway_handler_responses.go": (
        ("Responses", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
    ),
    "backend/internal/handler/gateway_helper.go": (
        ("withGroupModelAccessChannelMapping", "if strings.TrimSpace(mapping.MappedModel) == \"\" {"),
        ("bindGroupModelAccessChannelMapping", "if c == nil || c.Request == nil {"),
        ("bindGroupModelAccessChannelMapping", "if mapping.Mapped {"),
        ("bindGroupModelAccessChannelMapping", "if !enforceGroupModelAccess(c, mapping.MappedModel) {"),
        ("enforceGroupModelAccess", "if c == nil || c.Request == nil {"),
        ("enforceGroupModelAccess", "if err := service.CheckGroupModelAccess(c.Request.Context(), model); err != nil {"),
        ("bindGroupModelAccessFallbackModel", "if c == nil || c.Request == nil || strings.TrimSpace(model) == \"\" {"),
    ),
    "backend/internal/handler/gemini_v1beta_handler.go": (
        ("GeminiV1BetaListModels", "if err != nil {"),
        ("GeminiV1BetaListModels", "if apiKey.Group != nil {"),
        ("GeminiV1BetaListModels", "if err != nil {"),
        ("GeminiV1BetaListModels", "if apiKey.Group != nil {"),
        ("GeminiV1BetaListModels", "if filterErr != nil {"),
        ("GeminiV1BetaListModels", "if changed {"),
        ("GeminiV1BetaListModels", "if models, ok := customGeminiModelsList(apiKey.Group); ok {"),
        ("GeminiV1BetaModels", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
        ("GeminiV1BetaGetModel", "if !enforceGroupModelAccess(c, modelName) {"),
    ),
    "backend/internal/handler/gateway_web_search.go": (
        ("WebSearch", "if service.IsGroupModelBlockedError(err) {"),
        ("doGrokNativeWebSearch", "if upstreamModel == \"\" {"),
        ("doGrokNativeWebSearch", "if !enforceGroupModelAccess(c, upstreamModel) {"),
    ),
    "backend/internal/handler/image_task_handler.go": (
        ("run", "if !h.refreshGroupModelAccessBeforeRun(taskID, taskCtx) {"),
        ("refreshGroupModelAccessBeforeRun", "if h == nil || h.openAI == nil || h.openAI.apiKeyService == nil || taskCtx == nil || taskCtx.Request == nil {"),
        ("refreshGroupModelAccessBeforeRun", "if !ok || apiKey == nil || apiKey.ID <= 0 {"),
        ("refreshGroupModelAccessBeforeRun", "if err != nil || latest == nil || latest.Group == nil {"),
        ("refreshGroupModelAccessBeforeRun", "if accessErr == nil {"),
        ("refreshGroupModelAccessBeforeRun", "if service.IsGroupModelBlockedError(accessErr) {"),
    ),
    "backend/internal/handler/no_account_error.go": (
        ("classifyNoAccountErrorFromGin", "if classification.LocalPolicyDenied && c != nil {"),
    ),
    "backend/internal/handler/openai_alpha_search.go": (
        ("AlphaSearch", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
    ),
    "backend/internal/handler/openai_chat_completions.go": (
        ("ChatCompletions", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
    ),
    "backend/internal/handler/openai_codex_models_handler.go": (
        ("CodexModels", "if filterManifest {"),
        ("CodexModels", "if manifest.ETag != \"\" {"),
        ("CodexModels", "if filterErr != nil {"),
        ("CodexModels", "if changed {"),
        ("CodexModels", "if manifest.ETag != \"\" {"),
    ),
    "backend/internal/handler/openai_embeddings.go": (
        ("Embeddings", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
    ),
    "backend/internal/handler/openai_gateway_count_tokens.go": (
        ("CountTokens", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
    ),
    "backend/internal/handler/openai_gateway_handler.go": (
        ("Responses", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
        ("Messages", "if !bindGroupModelAccessChannelMapping(c, channelMappingMsg) {"),
        ("ResponsesWebSocket", "if accessErr := service.CheckGroupModelAccess(ctx, reqModel); accessErr != nil {"),
        ("ResponsesWebSocket", "if channelMappingWS.Mapped {"),
        ("ResponsesWebSocket", "if accessErr := service.CheckGroupModelAccess(ctx, channelMappingWS.MappedModel); accessErr != nil {"),
        ("ResponsesWebSocket", "if cls.ModelNotFound {"),
        ("ResponsesWebSocket", "} else if lastFailoverErr != nil {"),
        ("ResponsesWebSocket", "if cls.ModelNotFound {"),
        ("ResponsesWebSocket", "} else if lastFailoverErr != nil {"),
        ("ResponsesWebSocket", "if accessErr := service.CheckGroupModelAccess(ctx, model); accessErr != nil {"),
        ("ResponsesWebSocket", "if mapping.Mapped {"),
        ("ResponsesWebSocket", "if accessErr := service.CheckGroupModelAccess(turnAccessCtx, mapping.MappedModel); accessErr != nil {"),
        ("ResponsesWebSocket", "if accessErr := service.CheckOpenAIAccountModelAccess(turnAccessCtx, account, mapping.MappedModel, false); accessErr != nil {"),
        ("errorResponse", "if status == http.StatusNotFound && errType == \"model_not_found\" {"),
        ("errorResponse", "if writeResponsesFailedSSE(c, errType, \"\", message) {"),
        ("handleStreamingAwareErrorWithCode", "if writeResponsesFailedSSE(c, errType, code, message) {"),
        ("writeGroupModelBlockedWSError", "if conn == nil {"),
        ("writeGroupModelBlockedWSError", "if ctx == nil {"),
        ("writeGroupModelBlockedWSError", "if err != nil {"),
        ("rejectIfCyberSessionBlocked", "if h.contentModerationService == nil ||"),
        ("rejectIfCyberSessionBlocked", "if writeResponsesFailedSSE(c, \"permission_error\", \"\", cyberSessionBlockedClientMsg) {"),
        ("recordCyberPolicyIfMarked", "if cyberPolicyInScope && gwSvc != nil && cyberBlockKey != \"\" {"),
        ("normalizeCodexCallOutputBootstrap", "if !ok || (!allowHistoricalContext && strings.TrimSpace(value) != \"\") {"),
        ("normalizeCodexCallOutputBootstrap", "if allowHistoricalContext && strings.TrimSpace(stringField(item, \"call_id\")) != \"\" {"),
        ("normalizeCodexCallOutputBootstrap", "if allowHistoricalContext && strings.TrimSpace(stringField(item, \"id\")) != \"\" {"),
        ("normalizeCodexCallOutputBootstrap", "if isCandidate(item) {"),
        ("normalizeCodexCallOutputBootstrap", "if strings.HasSuffix(typ, \"_call\") || isResponsesCallOutputType(typ) {"),
        ("normalizeCodexCallOutputBootstrap", "if typ == \"item_reference\" {"),
    ),
    "backend/internal/handler/openai_images.go": (
        ("Images", "if !bindGroupModelAccessChannelMapping(c, channelMapping) {"),
    ),
    "backend/internal/handler/openai_live.go": (
        ("Live", "if service.IsGroupModelBlockedError(err) {"),
        ("Live", "if model == \"\" {"),
        ("Live", "if errors.Is(err, service.ErrNoAvailableAccounts) {"),
        ("Live", "if cls.ModelNotFound {"),
    ),
    "backend/internal/server/middleware/api_key_auth.go": (
        ("apiKeyAuthWithSubscription", "if !bindAndEnforceGroupModelAccess(c, apiKey) {"),
        ("apiKeyAuthWithSubscription", "if !bindAndEnforceGroupModelAccess(c, apiKey) {"),
    ),
    "backend/internal/server/middleware/api_key_auth_google.go": (
        ("APIKeyAuthWithSubscriptionGoogle", "if !bindAndEnforceGroupModelAccess(c, apiKey) {"),
        ("APIKeyAuthWithSubscriptionGoogle", "if !bindAndEnforceGroupModelAccess(c, apiKey) {"),
    ),
    "backend/internal/server/routes/gateway.go": (
        ("compositeTargetPlatformMiddleware", "if compositeMappedModelBlocked(c, decision.UpstreamModel) {"),
        ("compositeGeminiTargetPlatformMiddleware", "if compositeMappedModelBlocked(c, decision.UpstreamModel) {"),
        ("compositeMappedModelBlocked", "if c == nil || c.Request == nil {"),
        ("compositeMappedModelBlocked", "if err := service.CheckGroupModelAccess(c.Request.Context(), model); err == nil {"),
    ),
    "backend/internal/service/admin_group.go": (
        ("GetGroupModelsListCandidates", "if model == \"\" {"),
        ("GetGroupModelsListCandidates", "if _, ok := seen[model]; ok {"),
        ("GetGroupModelsListCandidates", "for requestedModel, upstreamModel := range acc.GetModelMapping() {"),
        ("GetGroupModelsListCandidates", "if selectedGroup != nil {"),
        ("GetGroupModelsListCandidates", "for requestedModel, upstreamModel := range cfg.ExactModelMappings {"),
        ("GetGroupModelsListCandidates", "if id > 0 && platform == PlatformComposite && s.compositeRouteRepo != nil {"),
        ("GetGroupModelsListCandidates", "if err != nil {"),
        ("GetGroupModelsListCandidates", "for _, route := range routes {"),
        ("GetGroupModelsListCandidates", "if id > 0 && s.channelRepo != nil {"),
        ("GetGroupModelsListCandidates", "if err != nil {"),
        ("GetGroupModelsListCandidates", "for _, channel := range channels {"),
        ("GetGroupModelsListCandidates", "if !containsInt64(channel.GroupIDs, id) {"),
        ("GetGroupModelsListCandidates", "for mappingPlatform, mapping := range channel.ModelMapping {"),
        ("GetGroupModelsListCandidates", "if platform != PlatformComposite && mappingPlatform != platform {"),
        ("GetGroupModelsListCandidates", "for requestedModel, upstreamModel := range mapping {"),
        ("CreateGroup", "if math.IsNaN(input.MinimumBalance) || math.IsInf(input.MinimumBalance, 0) || input.MinimumBalance < 0 {"),
        ("UpdateGroup", "if input.MinimumBalance != nil {"),
        ("UpdateGroup", "if math.IsNaN(*input.MinimumBalance) || math.IsInf(*input.MinimumBalance, 0) || *input.MinimumBalance < 0 {"),
        ("AdminUpdateAPIKeyGroupID", "if (*groupID == 0 && apiKey.GroupID == nil) ||"),
        ("AdminUpdateAPIKeyGroupID", "if err := s.apiKeyRepo.Update(ctx, apiKey, APIKeyUpdateFields{GroupID: true}); err != nil {"),
        ("AdminUpdateAPIKeyGroupID", "if s.authCacheInvalidator != nil {"),
        ("AdminUpdateAPIKeyGroupID", "if err := s.checkGroupMinimumBalanceForUser(ctx, apiKey.UserID, group); err != nil {"),
        ("ReplaceUserGroup", "if migrated > 0 {"),
        ("ReplaceUserGroup", "if err := s.checkGroupMinimumBalanceForUser(opCtx, userID, newGroup); err != nil {"),
        ("ReplaceUserGroup", "if err := s.userRepo.AddGroupToAllowedGroups(opCtx, userID, newGroupID); err != nil {"),
        ("checkGroupMinimumBalanceForUser", "if group == nil || group.MinimumBalance <= 0 {"),
        ("checkGroupMinimumBalanceForUser", "if s.userRepo == nil {"),
        ("checkGroupMinimumBalanceForUser", "if err != nil {"),
    ),
    "backend/internal/service/antigravity_gateway_claude.go": (
        ("Forward", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
    ),
    "backend/internal/service/antigravity_gateway_compat.go": (
        ("prepareAntigravityCompatCall", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
    ),
    "backend/internal/service/antigravity_gateway_gemini.go": (
        ("ForwardGemini", "if mappedModel != \"\" {"),
        ("ForwardGemini", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
        ("ForwardGemini", "if accessErr := enforceResolvedModelAccess(ctx, c, fallbackModel); accessErr != nil {"),
    ),
    "backend/internal/service/antigravity_gateway_upstream.go": (
        ("ForwardUpstream", "if err := enforceResolvedModelAccess(ctx, c, originalModel); err != nil {"),
    ),
    "backend/internal/service/batch_image_public.go": (
        ("Submit", "if err != nil {"),
        ("Submit", "if err := CheckGroupModelAccess(ctx, normalized.Model); err != nil {"),
        ("Submit", "if group != nil && group.MinimumBalance > 0 {"),
        ("Submit", "if s.UserRepo == nil {"),
        ("Submit", "if err != nil {"),
        ("Submit", "if err := groupaccess.CheckMinimumBalance(group.ID, group.Name, user.Balance, group.MinimumBalance); err != nil {"),
        ("Submit", "if policyErr == nil {"),
        ("Submit", "if policyErr == nil {"),
        ("Submit", "if policyErr != nil {"),
        ("Submit", "if releaseErr := s.releaseFailedSubmitHold(ctx, job, requestHash); releaseErr != nil {"),
        ("ListModels", "if err != nil {"),
        ("ListModels", "if modelAccessBlocksGatewayAccount(ctx, &account, model) {"),
        ("selectProviderAndAccount", "if accessErr := CheckGatewayAccountModelAccess(ctx, &account, model); accessErr != nil {"),
        ("selectProviderAndAccount", "if blockedErr != nil {"),
    ),
    "backend/internal/service/gateway_bedrock.go": (
        ("forwardBedrock", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
    ),
    "backend/internal/service/gateway_count_tokens.go": (
        ("ForwardCountTokens", "if model := resolveGatewayAccountModelForAccess(ctx, account, parsed.Model); model != \"\" {"),
        ("ForwardCountTokens", "if err := enforceResolvedModelAccess(ctx, c, model); err != nil {"),
    ),
    "backend/internal/service/gateway_forward.go": (
        ("Forward", "if model := resolveGatewayAccountModelForAccess(ctx, account, parsed.Model); model != \"\" {"),
        ("Forward", "if err := enforceResolvedModelAccess(ctx, c, model); err != nil {"),
    ),
    "backend/internal/service/gateway_forward_as_chat_completions.go": (
        ("ForwardAsChatCompletions", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
    ),
    "backend/internal/service/gateway_forward_as_responses.go": (
        ("ForwardAsResponses", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
    ),
    "backend/internal/service/gateway_model_availability.go": (
        ("FilterModelsByGroupAccess", "if policy.Empty() || len(models) == 0 {"),
        ("FilterModelsByGroupAccess", "if groupID != nil {"),
        ("FilterModelsByGroupAccess", "for _, rawModel := range models {"),
        ("FilterModelsByGroupAccess", "if model == \"\" || policy.Blocks(model) {"),
        ("FilterModelsByGroupAccess", "if groupID != nil {"),
        ("FilterModelsByGroupAccess", "if group != nil && group.Platform == PlatformComposite {"),
        ("FilterModelsByGroupAccess", "if decision, ok, resolveErr := s.resolveCompositeRouteDecision(ctx, group, model, CompositeRouteEndpointAny); resolveErr == nil && ok {"),
        ("FilterModelsByGroupAccess", "if mapping, _ := s.ResolveChannelMappingAndRestrict(modelCtx, groupID, routingModel); mapping.Mapped {"),
        ("FilterModelsByGroupAccess", "if group != nil && group.AllowMessagesDispatch {"),
        ("FilterModelsByGroupAccess", "if fallbackModel := group.ResolveMessagesDispatchModel(model); fallbackModel != \"\" {"),
        ("FilterModelsByGroupAccess", "if diagnosis.HasAccountsInPool && !diagnosis.HasModelSupport {"),
        ("FilterGeminiModelsResponse", "if err := json.Unmarshal(body, &envelope); err != nil {"),
        ("FilterGeminiModelsResponse", "if err := json.Unmarshal(envelope[\"models\"], &models); err != nil {"),
        ("FilterGeminiModelsResponse", "for _, raw := range models {"),
        ("FilterGeminiModelsResponse", "if json.Unmarshal(raw, &item) == nil {"),
        ("FilterGeminiModelsResponse", "for _, model := range allowedByPolicy {"),
        ("FilterGeminiModelsResponse", "for _, model := range displayModels {"),
        ("FilterGeminiModelsResponse", "for _, raw := range models {"),
        ("FilterGeminiModelsResponse", "if err := json.Unmarshal(raw, &item); err != nil || strings.TrimSpace(item.Name) == \"\" {"),
        ("FilterGeminiModelsResponse", "if !policyOK || (displayEnabled && !displayOK) {"),
        ("FilterGeminiModelsResponse", "if !changed {"),
        ("FilterGeminiModelsResponse", "if err != nil {"),
        ("DiagnoseModelAvailabilityForPlatform", "if modelAccessBlocksGatewayAccount(ctx, &accounts[i], requestedModel) &&"),
    ),
    "backend/internal/service/gateway_scheduling.go": (
        ("isModelSupportedByAccountWithContext", "if modelAccessBlocksGatewayAccount(ctx, account, requestedModel) {"),
        ("modelAccessBlocksGatewayAccount", "if account == nil || groupmodelaccess.FromContext(ctx).Empty() {"),
        ("resolveGatewayAccountModelForAccess", "if account == nil {"),
        ("resolveGatewayAccountModelForAccess", "switch {"),
        ("resolveGatewayAccountModelForAccess", "if enabled, ok := ThinkingEnabledFromContext(ctx); ok {"),
        ("resolveGatewayAccountModelForAccess", "if mapped, ok := ResolveBedrockModelID(account, model); ok {"),
        ("resolveGatewayAccountModelForAccess", "if mapped, matched := account.ResolveMappedModel(model); matched {"),
    ),
    "backend/internal/service/gemini_chat_completions_compat_service.go": (
        ("forwardClaudeBodyAsChatCompletions", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
    ),
    "backend/internal/service/gemini_messages_compat_service.go": (
        ("Forward", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
        ("ForwardNative", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
    ),
    "backend/internal/service/grok_audio.go": (
        ("ForwardGrokVoice", "if requestedModel := strings.TrimSpace(gjson.GetBytes(body, \"model\").String()); requestedModel != \"\" {"),
        ("ForwardGrokVoice", "if upstreamModel == \"\" {"),
        ("ForwardGrokVoice", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
        ("ProxyGrokRealtime", "if err := enforceResolvedModelAccess(ctx, c, model); err != nil {"),
    ),
    "backend/internal/service/grok_media.go": (
        ("ForwardGrokMedia", "if endpoint.RequiresRequestBody() {"),
        ("ForwardGrokMedia", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/group_models_list.go": (
    ),
    "backend/internal/service/openai_alpha_search.go": (
        ("ForwardAlphaSearch", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_embeddings.go": (
        ("ForwardEmbeddings", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_gateway_chat_completions.go": (
        ("ForwardAsChatCompletions", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_gateway_chat_completions_raw.go": (
        ("forwardAsRawChatCompletions", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_gateway_count_tokens.go": (
        ("ForwardCountTokensAsAnthropic", "if err := enforceResolvedModelAccess(ctx, c, prepared.UpstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_gateway_forward.go": (
        ("Forward", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_gateway_grok.go": (
        ("forwardGrokResponses", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_gateway_messages.go": (
        ("ForwardAsAnthropic", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_gateway_messages_chat_fallback.go": (
        ("forwardAnthropicViaRawChatCompletions", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_gateway_model_availability.go": (
        ("DiagnoseModelAvailabilityForPlatform", "if modelAccessBlocksOpenAIAccount(ctx, &accounts[i], requestedModel, false) {"),
    ),
    "backend/internal/service/openai_gateway_scheduling.go": (
        ("isOpenAICompatibleAccountEligibleForRequestBeforeProfit", "if modelAccessBlocksOpenAIAccount(ctx, account, requestedModel, requireCompact) {"),
        ("modelAccessBlocksOpenAIAccount", "if account == nil || groupmodelaccess.FromContext(ctx).Empty() {"),
        ("resolveOpenAIAccountModelForAccess", "if account == nil {"),
        ("resolveOpenAIAccountModelForAccess", "if requireCompact {"),
    ),
    "backend/internal/service/openai_images.go": (
        ("forwardOpenAIImagesAPIKey", "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {"),
    ),
    "backend/internal/service/openai_images_responses.go": (
        ("forwardOpenAIImagesOAuth", "if !direct && isOpenAIImagesMainModelError(resp.StatusCode, respBody) {"),
        ("forwardOpenAIImagesOAuth", "if !parsed.Stream {"),
        ("forwardOpenAIImagesOAuth", "if direct && (resp.StatusCode == http.StatusNotFound || resp.StatusCode == http.StatusMethodNotAllowed) {"),
        ("forwardOpenAIImagesOAuth", "if direct {"),
        ("forwardOpenAIImagesOAuth", "if direct {"),
        ("forwardOpenAIImagesOAuth", "if direct {"),
        ("forwardOpenAIImagesOAuth", "if direct {"),
        ("forwardOpenAIImagesOAuth", "if err != nil {"),
        ("forwardOpenAIImagesOAuth", "if err := validateOpenAIImagesModel(upstreamModel); err != nil {"),
        ("handleOpenAIImagesErrorResponse", "if account.IsOpenAIOAuthLike() && isOpenAIImagesMainModelError(resp.StatusCode, body) {"),
        ("handleOpenAIImagesOAuthResponseError", "if !responseWritten {"),
        ("handleOpenAIImagesOAuthResponseError", "if isOpenAIImagesMainModelError(upstreamErr.StatusCode, openAIImagesUpstreamErrorResponseBody(upstreamErr)) {"),
        ("forwardOpenAIImagesOAuth", "if err := enforceResolvedModelAccess(ctx, c, requestModel); err != nil {"),
    ),
    "backend/internal/service/openai_live.go": (
        ("liveRequestModel", "if request == nil {"),
        ("liveRequestModel", "if model == \"\" {"),
        ("CreateLiveCall", "if err := CheckGroupModelAccess(ctx, requestedModel); err != nil {"),
        ("CreateLiveCall", "if accessErr := CheckOpenAIAccountModelAccess(ctx, account, requestedModel, false); accessErr != nil {"),
        ("CreateLiveCall", "if selection.ReleaseFunc != nil {"),
        ("createUpstreamLiveCall", "if err := enforceResolvedModelAccess(ctx, nil, upstreamModel); err != nil {"),
        ("createUpstreamLiveCall", "if strings.TrimSpace(gjson.GetBytes(request.Session, \"model\").String()) != \"\" && upstreamModel != requestedModel {"),
    ),
    "frontend/src/views/admin/GroupsView.vue": (
        ("handleCreateGroup", "if (minimumBalance === null) {"),
        ("handleUpdateGroup", "if (minimumBalance === null) {"),
    ),
    "frontend/src/views/admin/groupModelAllowlist.ts": (
    ),
})

_v0184_codex_models_control = Counter(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/openai_codex_models_handler.go"
    ]
)
_v0184_codex_models_control.subtract((
    ("CodexModels", "if filterManifest {"),
    ("CodexModels", 'if manifest.ETag != "" {'),
    ("CodexModels", 'if manifest.ETag != "" {'),
))
_v0184_codex_models_control.update((
    ("CodexModels", "if len(apiKey.Group.ModelsListConfig.BlockedModels) > 0 {"),
    (
        "CodexModels",
        "if err := h.gatewayService.MergeGroupConfiguredCodexModels(c.Request.Context(), apiKey.Group, manifest, manifestIfNoneMatch); err != nil {",
    ),
    ("CodexModels", "if !manifest.NotModified {"),
    ("CodexModels", "if filterErr != nil {"),
    ("CodexModels", "if changed {"),
))
BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/openai_codex_models_handler.go",
)] = tuple(_v0184_codex_models_control.elements())
BASELINE_DELEGATE_VIEW_CONTROL[(
    "2ac784c51a5d0925b324efef2ba6b3446c364781",
    "backend/internal/handler/openai_codex_models_handler.go",
)] = BASELINE_DELEGATE_VIEW_CONTROL[(
    "e98ef32eb29aecd30d1def615912ec4dc93173f3",
    "backend/internal/handler/openai_codex_models_handler.go",
)]

# Official v0.2.0 leaves these exact Vendor sources unchanged from v0.1.185.
# Reuse only their already-reviewed baseline-bound deltas. Sources changed by
# v0.2.0 are reviewed and bound separately below so the new Vendor cannot
# inherit stale approvals implicitly.
_v0185_vendor_commit = "2ac784c51a5d0925b324efef2ba6b3446c364781"
_v020_vendor_commit = "aa236488351eb71e120fc2b6fb32e36b0374c918"
for _path in (
    "backend/internal/handler/gateway_web_search.go",
    "backend/internal/handler/openai_codex_models_handler.go",
    "backend/internal/service/openai_gateway_scheduling.go",
    "backend/internal/service/payment_config_service.go",
):
    BASELINE_DELEGATE_VIEW_CONTROL[(_v020_vendor_commit, _path)] = (
        BASELINE_DELEGATE_VIEW_CONTROL[(_v0185_vendor_commit, _path)]
    )
for _path in (
    "backend/internal/handler/openai_codex_models_handler.go",
    "backend/internal/service/grok_audio.go",
    "backend/internal/service/openai_gateway_scheduling.go",
    "backend/internal/service/payment_config_service.go",
):
    BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v020_vendor_commit, _path)] = (
        BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v0185_vendor_commit, _path)]
    )
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v020_vendor_commit,
    "backend/internal/handler/no_account_error.go",
)] = (
    ("classifyNoAccountErrorFromGin", "if c != nil {"),
    ("classifyNoAccountErrorFromGin", "if classification.LocalPolicyDenied {"),
    ("classifyNoAccountErrorFromGin", "} else if classification.ModelNotFound {"),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v020_vendor_commit,
    "backend/internal/handler/openai_gateway_handler.go",
)] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0185_vendor_commit,
    "backend/internal/handler/openai_gateway_handler.go",
)]
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v020_vendor_commit,
    "backend/internal/service/openai_gateway_chat_completions.go",
)] = (
    ("forwardAsChatCompletions", "enforceResolvedModelAccess"),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v020_vendor_commit,
    "backend/internal/service/openai_gateway_chat_completions.go",
)] = (
    (
        "forwardAsChatCompletions",
        "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {",
    ),
)

# Official v0.2.1 owns some previously Custom calls and rewrites several
# protected sources. Bind the reviewed remainder to the exact new Vendor
# commit instead of letting an older baseline approval apply implicitly.
_v021_vendor_commit = "578785ee7fb35030b094b69624efe25670a36f5f"


def _reviewed_baseline_delta(
    entries: tuple[tuple[str, str], ...],
    *,
    remove: tuple[tuple[str, str], ...] = (),
    add: tuple[tuple[str, str], ...] = (),
) -> tuple[tuple[str, str], ...]:
    reviewed = Counter(entries)
    reviewed.subtract(remove)
    if any(count < 0 for count in reviewed.values()):
        raise ValueError("baseline delta removes an entry that is not approved")
    reviewed.update(add)
    return tuple(reviewed.elements())


BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v021_vendor_commit,
    "backend/internal/handler/gateway_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/gateway_handler.go"
    ],
    remove=(
        ("errorResponse", "h.errorResponseWithCode"),
        ("handleConcurrencyError", "h.handleStreamingAwareErrorWithCode"),
        ("handleStreamingAwareError", "h.handleStreamingAwareErrorWithCode"),
    ),
)
for _path in (
    "backend/internal/service/openai_gateway_scheduling.go",
    "backend/internal/service/payment_config_service.go",
):
    BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v021_vendor_commit, _path)] = (
        BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v020_vendor_commit, _path)]
    )
for _path in (
    "backend/internal/handler/gateway_web_search.go",
    "backend/internal/handler/no_account_error.go",
    "backend/internal/service/openai_gateway_scheduling.go",
    "backend/internal/service/payment_config_service.go",
):
    BASELINE_DELEGATE_VIEW_CONTROL[(_v021_vendor_commit, _path)] = (
        BASELINE_DELEGATE_VIEW_CONTROL[(_v020_vendor_commit, _path)]
    )

BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v021_vendor_commit,
    "backend/internal/handler/gemini_v1beta_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/gemini_v1beta_handler.go"
    ],
    remove=(("GeminiV1BetaListModels", "customGeminiModelsList"),),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v021_vendor_commit,
    "backend/internal/handler/gemini_v1beta_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/gemini_v1beta_handler.go"
    ],
    remove=((
        "GeminiV1BetaListModels",
        "if models, ok := customGeminiModelsList(apiKey.Group); ok {",
    ),),
)

BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v021_vendor_commit,
    "backend/internal/handler/openai_codex_models_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/openai_codex_models_handler.go"
    ],
    remove=(
        ("CodexModels", "apiKey.Group.CustomModelsListEnabled"),
        ("CodexModels", "apiKey.Group.CustomModelsListEnabled"),
        ("CodexModels", "c.Header"),
    ),
    add=(
        ("CodexModels", "c.Request.Context"),
        ("CodexModels", "h.errorResponse"),
        ("CodexModels", "service.FilterCodexModelsManifest"),
    ),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v021_vendor_commit,
    "backend/internal/handler/openai_codex_models_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/openai_codex_models_handler.go"
    ],
    remove=(
        ("CodexModels", "if filterManifest {"),
        ("CodexModels", 'if manifest.ETag != "" {'),
        ("CodexModels", 'if manifest.ETag != "" {'),
    ),
    add=(
        ("CodexModels", "if !manifest.NotModified {"),
        ("CodexModels", "if changed {"),
        (
            "CodexModels",
            "if err := h.gatewayService.MergeGroupConfiguredCodexModels(c.Request.Context(), apiKey.Group, manifest, manifestIfNoneMatch); err != nil {",
        ),
        ("CodexModels", "if filterErr != nil {"),
        (
            "CodexModels",
            "if len(apiKey.Group.ModelsListConfig.BlockedModels) > 0 {",
        ),
    ),
)

BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v021_vendor_commit,
    "backend/internal/handler/openai_gateway_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/openai_gateway_handler.go"
    ],
    remove=(
        ("acquireOpenAIAccountSlot", "h.handleStreamingAwareErrorWithCode"),
        ("clearCyberPolicyTurnState", "clearCyberPolicyAttemptState"),
        ("handleConcurrencyError", "h.handleStreamingAwareErrorWithCode"),
        ("isCodexAutomationCandidate", "validCodexAutomationHeartbeat"),
        ("normalizeCodexCallOutputBootstrap", "stringField"),
        ("normalizeCodexCallOutputBootstrap", "stringField"),
        ("normalizeCodexCallOutputBootstrap", "strings.TrimSpace"),
        ("normalizeCodexCallOutputBootstrap", "strings.TrimSpace"),
        ("normalizeCodexCallOutputBootstrap", "strings.TrimSpace"),
        ("normalizeCodexCallOutputBootstrap", "strings.TrimSpace"),
        ("recordCyberPolicyIfMarked", "c.Request.Context"),
        ("recordCyberPolicyIfMarked", "cmSvc.CyberPolicyGroupInScope"),
    ),
    add=(
        ("ResponsesWebSocket", "clearCyberPolicyTurnState"),
        ("ResponsesWebSocket", "strings.TrimSpace"),
        ("ResponsesWebSocket", "strings.TrimSpace"),
        ("acquireImageGenerationSlot", "h.handleStreamingAwareError"),
    ),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v021_vendor_commit,
    "backend/internal/handler/openai_gateway_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/openai_gateway_handler.go"
    ],
    remove=(
        (
            "errorResponse",
            'if writeResponsesFailedSSE(c, errType, "", message) {',
        ),
        (
            "handleStreamingAwareErrorWithCode",
            "if writeResponsesFailedSSE(c, errType, code, message) {",
        ),
        (
            "normalizeCodexCallOutputBootstrap",
            'if !ok || (!allowHistoricalContext && strings.TrimSpace(value) != "") {',
        ),
        (
            "normalizeCodexCallOutputBootstrap",
            'if allowHistoricalContext && strings.TrimSpace(stringField(item, "call_id")) != "" {',
        ),
        (
            "normalizeCodexCallOutputBootstrap",
            'if allowHistoricalContext && strings.TrimSpace(stringField(item, "id")) != "" {',
        ),
        ("normalizeCodexCallOutputBootstrap", "if isCandidate(item) {"),
        (
            "normalizeCodexCallOutputBootstrap",
            'if strings.HasSuffix(typ, "_call") || isResponsesCallOutputType(typ) {',
        ),
        (
            "normalizeCodexCallOutputBootstrap",
            'if typ == "item_reference" {',
        ),
        (
            "recordCyberPolicyIfMarked",
            'if cyberPolicyInScope && gwSvc != nil && cyberBlockKey != "" {',
        ),
        (
            "rejectIfCyberSessionBlocked",
            'if writeResponsesFailedSSE(c, "permission_error", "", cyberSessionBlockedClientMsg) {',
        ),
        ("writeGroupModelBlockedWSError", "if conn == nil {"),
        ("writeGroupModelBlockedWSError", "if ctx == nil {"),
        ("writeGroupModelBlockedWSError", "if err != nil {"),
    ),
    add=(
        ("Responses", "if channelMapping.Mapped {"),
        (
            "ResponsesWebSocket",
            'if channelMappingWS.Mapped && strings.TrimSpace(channelMappingWS.MappedModel) != "" {',
        ),
        (
            "ResponsesWebSocket",
            "if service.GetOpsCyberPolicy(c) != nil {",
        ),
    ),
)

BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v021_vendor_commit,
    "backend/internal/service/grok_audio.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/grok_audio.go"
    ],
    add=(("ProxyGrokRealtime", "firstNonEmpty"),),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v021_vendor_commit,
    "backend/internal/service/openai_gateway_chat_completions.go",
)] = (("forwardAsChatCompletions", "enforceResolvedModelAccess"),)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v021_vendor_commit,
    "backend/internal/service/openai_gateway_chat_completions.go",
)] = ((
    "forwardAsChatCompletions",
    "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {",
),)

BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v021_vendor_commit,
    "frontend/src/views/admin/GroupsView.vue",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "frontend/src/views/admin/GroupsView.vue"
    ],
    remove=(
        ("<top-level>", "modelsListEndpoint"),
        ("<top-level>", "modelsListEndpoint"),
        ("<top-level>", "modelsListEndpoint"),
        ("<top-level>", "modelsListEndpoint"),
        ("handleUpdateGroup", "appStore.showError"),
        ("handleUpdateGroup", "t"),
    ),
)

APPROVED_DELEGATE_VIEW_ORCHESTRATION: dict[str, tuple[tuple[str, str], ...]] = {
    "backend/internal/handler/gemini_v1beta_handler.go": (
        (
            "GeminiV1BetaListModels",
            "filterAndWriteModels(antigravity.FallbackGeminiModelsList(), service.PlatformAntigravity)",
        ),
        (
            "GeminiV1BetaListModels",
            "filterAndWriteModels(gemini.FallbackModelsList(), service.PlatformGemini)",
        ),
        (
            "GeminiV1BetaListModels",
            "filterAndWriteModels(gemini.FallbackModelsList(), service.PlatformGemini)",
        ),
        (
            "customGeminiModelsList",
            "models = append(models, gemini.FallbackModel(modelID))",
        ),
    ),
    "backend/internal/service/openai_gateway_scheduling.go": (
        (
            "resolveOpenAIAccountModelForAccess",
            "upstreamModel := resolveOpenAIForwardModel(account, baseModel, groupmodelaccess.FallbackModel(ctx))",
        ),
    ),
}

# Keep the pre-upgrade approval surface immutable for the trusted v0.2.1
# baseline before applying the v0.2.4-specific additions below. This lets the
# control-plane contract land on main first while continuing to validate both
# the current tree and the pending official candidate exactly.
for _path, _calls in tuple(APPROVED_DELEGATE_VIEW_CALL_DELTAS.items()):
    BASELINE_DELEGATE_VIEW_CALL_DELTAS.setdefault(
        (_v021_vendor_commit, _path),
        _calls,
    )
for _path, _control in tuple(APPROVED_DELEGATE_VIEW_CONTROL.items()):
    BASELINE_DELEGATE_VIEW_CONTROL.setdefault(
        (_v021_vendor_commit, _path),
        _control,
    )

_v024_vendor_commit = "5de5e2bed035d43591a2e10e51f420ef6a84eb98"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v024_vendor_commit,
    "backend/internal/handler/gateway_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/gateway_handler.go"
    ],
    add=(
        ("AntigravityModels", "apiKey.Group.ModelAllowlist.Allows"),
        ("AntigravityModels", "apiKey.Group.ModelAllowlistEnabled"),
        ("CountTokens", "context.Background"),
        ("CountTokens", "h.gatewayService.ReleaseAccountSession"),
        ("Messages", "applyAnthropicReasoningEffortPolicyForRequest"),
        ("Messages", "context.Background"),
        ("Messages", "context.Background"),
        ("Messages", "context.Background"),
        ("Messages", "context.Background"),
        ("Messages", "h.errorResponse"),
        ("Messages", "h.gatewayService.ReleaseAccountSession"),
        ("Messages", "h.gatewayService.ReleaseAccountSession"),
        ("Messages", "h.gatewayService.ReleaseAccountSession"),
        ("Messages", "h.gatewayService.ReleaseAccountSession"),
        ("Messages", "parsedReq.Body.Bytes"),
        ("Messages", "parsedReq.ReplaceBody"),
        ("Messages", "reqLog.Warn"),
        ("Messages", "respondOpenAIReasoningEffortPolicyError"),
        ("Messages", "zap.Error"),
        ("Models", "apiKey.Group.ModelAllowlist.FilterForListing"),
        ("Models", "apiKey.Group.ModelAllowlist.FilterForListing"),
        ("Models", "apiKey.Group.ModelAllowlistEnabled"),
        ("Models", "apiKey.Group.ModelAllowlistEnabled"),
        ("Models", "c.JSON"),
        ("Models", "c.JSON"),
        ("Models", "c.JSON"),
        ("Models", "h.pinnedOpenAIModels"),
        ("Models", "modelListingSource"),
        ("Models", "writeAllowlistedModelsList"),
        ("Models", "writeAllowlistedModelsList"),
        ("codexModelIDsForGroup", "group.ModelAllowlist.FilterForListing"),
        ("codexModelIDsForGroup", "group.ModelAllowlist.FilterForListing"),
        ("codexModelIDsForGroup", "group.ModelAllowlistEnabled"),
        ("codexModelIDsForGroup", "group.ModelAllowlistEnabled"),
        ("codexModelIDsForGroup", "modelListingSource"),
        ("modelListingSource", "mergeModelIDs"),
        ("writeAllowlistedModelsList", "writeModelsList"),
        ("writeAllowlistedModelsList", "writeOpenAIModelsList"),
        ("writeModelsList", "writeOpenAIModelsList"),
    ),
)
# The upgrade gate compares the candidate bridge with trusted Custom main. Keep
# the same reviewed additions in the current approved surface so that only
# these exact calls are accepted while the older Vendor-bound snapshots above
# remain immutable.
APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "backend/internal/handler/gateway_handler.go"
] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[
    (_v024_vendor_commit, "backend/internal/handler/gateway_handler.go")
]
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/handler/gateway_handler.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/gateway_handler.go"
    ],
    add=(
        (
            "AntigravityModels",
            "if apiKey, ok := middleware2.GetAPIKeyFromContext(c); ok && apiKey != nil && apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() {",
        ),
        (
            "AntigravityModels",
            "if apiKey.Group.ModelAllowlist.Allows(model.ID) {",
        ),
        ("Messages", "for _, acc := range sessionSlotAccounts {"),
        ("Messages", "for _, acc := range sessionSlotAccounts {"),
        ("Messages", "if err := parsedReq.ReplaceBody(policyBody); err != nil {"),
        (
            "Messages",
            "if policyBody, changed, err := applyAnthropicReasoningEffortPolicyForRequest(c, apiKey, body); err != nil {",
        ),
        ("Messages", "if upstreamServedSession {"),
        ("Messages", "} else if changed {"),
        (
            "Models",
            "if apiKey != nil && apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() {",
        ),
        (
            "Models",
            "if apiKey != nil && apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() {",
        ),
        ("Models", "if h.gatewayService != nil {"),
        ("Models", "if len(source) == 0 {"),
        (
            "Models",
            "if platform == service.PlatformOpenAI && apiKey != nil && apiKey.Group != nil &&",
        ),
        ("codexModelIDsForGroup", "if group.ModelAllowlistEnabled() {"),
        ("codexModelIDsForGroup", "if group.ModelAllowlistEnabled() {"),
        ("codexModelIDsForGroup", "if len(source) == 0 {"),
        (
            "compositeAvailableModels",
            "for _, platform := range []string{service.PlatformAnthropic, service.PlatformGemini, service.PlatformOpenAI, service.PlatformAntigravity, service.PlatformGrok, service.PlatformKimi, service.PlatformZhipu, service.PlatformDeepseek, service.PlatformMiniMax} {",
        ),
        (
            "defaultModelIDsForPlatform",
            "for _, concretePlatform := range []string{service.PlatformAnthropic, service.PlatformGemini, service.PlatformOpenAI, service.PlatformAntigravity, service.PlatformGrok, service.PlatformKimi, service.PlatformZhipu, service.PlatformDeepseek, service.PlatformMiniMax} {",
        ),
        ("writeModelsList", "if platform == service.PlatformOpenAI {"),
    ),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v024_vendor_commit,
    "backend/internal/handler/gemini_v1beta_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/gemini_v1beta_handler.go"
    ],
    add=(
        ("GeminiV1BetaListModels", "apiKey.Group.ModelAllowlistEnabled"),
        ("GeminiV1BetaListModels", "apiKey.Group.ModelAllowlistEnabled"),
        ("GeminiV1BetaListModels", "apiKey.Group.ModelAllowlistEnabled"),
        ("GeminiV1BetaListModels", "filterUpstreamGeminiModelsBody"),
    ),
)
APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "backend/internal/handler/gemini_v1beta_handler.go"
] = BASELINE_DELEGATE_VIEW_CALL_DELTAS[
    (_v024_vendor_commit, "backend/internal/handler/gemini_v1beta_handler.go")
]
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v024_vendor_commit,
    "backend/internal/handler/gemini_v1beta_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/gemini_v1beta_handler.go"
    ],
    add=(
        (
            "GeminiV1BetaListModels",
            "if apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() {",
        ),
        (
            "GeminiV1BetaListModels",
            "if apiKey.Group.ModelAllowlistEnabled() {",
        ),
        (
            "GeminiV1BetaListModels",
            "if filtered, _, ok := filterUpstreamGeminiModelsBody(body, apiKey.Group.ModelAllowlist); ok {",
        ),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/handler/gemini_v1beta_handler.go"
] = BASELINE_DELEGATE_VIEW_CONTROL[
    (_v024_vendor_commit, "backend/internal/handler/gemini_v1beta_handler.go")
]

# v0.2.4 adds the Responses WebSocket model-allowlist checks and the
# request-context guard to the existing OpenAI bridge. Keep the exact call
# surface reviewed while leaving the historical approvals above intact.
APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "backend/internal/handler/openai_gateway_handler.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/openai_gateway_handler.go"
    ],
    add=(
        ("ResponsesWebSocket", "apiKey.Group.ModelAllowlist.Allows"),
        ("ResponsesWebSocket", "apiKey.Group.ModelAllowlist.Allows"),
        ("ResponsesWebSocket", "apiKey.Group.ModelAllowlistEnabled"),
        ("ResponsesWebSocket", "apiKey.Group.ModelAllowlistEnabled"),
        ("ResponsesWebSocket", "append"),
        ("ResponsesWebSocket", "blockedModelAllowlistCandidate"),
        ("ResponsesWebSocket", "blockedModelAllowlistCandidate"),
        ("ResponsesWebSocket", "fmt.Sprintf"),
        ("ResponsesWebSocket", "fmt.Sprintf"),
        ("ResponsesWebSocket", "middleware2.MarkIngressRejected"),
        ("ResponsesWebSocket", "middleware2.MarkIngressRejected"),
        ("ResponsesWebSocket", "requestmodel.FromBodyCandidates"),
        ("ResponsesWebSocket", "requestmodel.FromBodyCandidates"),
        ("handleFailoverExhausted", "service.ExtractUpstreamErrorMessage"),
        ("handleFailoverExhausted", "service.IsOpenAICompatibleModelNotFound400"),
        ("handleFailoverExhausted", "service.SanitizeUpstreamErrorMessage"),
        ("handleFailoverExhausted", "service.SetOpsUpstreamError"),
        ("handleFailoverExhausted", "service.WriteOpenAIUpstreamClientError"),
        ("ensureForwardErrorResponse", "Err"),
        ("ensureForwardErrorResponse", "c.Request.Context"),
        ("ensureForwardErrorResponse", "c.Writer.WriteHeader"),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/handler/openai_gateway_handler.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/openai_gateway_handler.go"
    ],
    add=(
        (
            "ResponsesWebSocket",
            "if apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() && !apiKey.Group.ModelAllowlist.Allows(model) {",
        ),
        (
            "ResponsesWebSocket",
            "if apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() && !apiKey.Group.ModelAllowlist.Allows(reqModel) {",
        ),
        (
            "ResponsesWebSocket",
            "if blocked := blockedModelAllowlistCandidate(apiKey.Group, candidates); blocked != \"\" {",
        ),
        (
            "ResponsesWebSocket",
            "if blocked := blockedModelAllowlistCandidate(apiKey.Group, requestmodel.FromBodyCandidates(\"\", \"application/json\", firstMessage)); blocked != \"\" {",
        ),
        (
            "handleFailoverExhausted",
            "if statusCode == http.StatusBadRequest &&",
        ),
        (
            "ensureForwardErrorResponse",
            "if c.Request != nil && c.Request.Context().Err() != nil {",
        ),
    ),
)

# The v0.2.4 Gateway route consolidation and multipart model extraction are
# official additions that appear while comparing the candidate with trusted
# Custom main. Approve only their exact call surface; business orchestration
# remains denied by the control/orchestration checks below.
APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "backend/internal/server/routes/gateway.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/server/routes/gateway.go"
    ],
    add=(
        (
            ("RegisterGatewayRoutes", "antigravityV1.Use"),
            ("RegisterGatewayRoutes", "antigravityV1Beta.Use"),
            ("RegisterGatewayRoutes", "gateway.Use"),
            ("RegisterGatewayRoutes", "middleware.GroupModelAllowlist"),
            ("RegisterGatewayRoutes", "gemini.Use"),
            ("RegisterGatewayRoutes", "r.Handle"),
        )
        + (("RegisterGatewayRoutes", "rootRoute"),) * 36
        + (
            ("compositeRequestModelFromBody", "bytes.NewReader"),
            ("compositeRequestModelFromBody", "data.Bytes"),
            ("compositeRequestModelFromBody", "data.ReadFrom"),
            ("compositeRequestModelFromBody", "json.Unmarshal"),
            ("compositeRequestModelFromBody", "mime.ParseMediaType"),
            ("compositeRequestModelFromBody", "multipart.NewReader"),
            ("compositeRequestModelFromBody", "r.NextPart"),
            ("compositeTargetPlatformMiddleware", "c.FullPath"),
            ("compositeTargetPlatformMiddleware", "requestmodel.FromBodyForRoute"),
            ("compositeTargetPlatformMiddleware", "requestmodel.JSONModelPathForRoute"),
            ("compositeTargetPlatformMiddleware", "requestmodel.ResetRequestBody"),
        )
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/server/routes/gateway.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/server/routes/gateway.go"
    ],
    add=(
        (
            "compositeRequestModelFromBody",
            "for { p, err := r.NextPart(); if err != nil { return \"\" }; data := new(bytes.Buffer); data.ReadFrom(p); var v struct{ Model string `json:\"model\"` }; if json.Unmarshal(data.Bytes(), &v)==nil && v.Model!=\"\" { return v.Model } }",
        ),
        (
            "compositeTargetPlatformMiddleware",
            "if _, modelPath := requestmodel.JSONModelPathForRoute(routePath, body); modelPath != \"\" {",
        ),
    ),
)

APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "backend/internal/service/admin_group.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/admin_group.go"
    ],
    add=(
        ("BatchSetGroupRPMOverrides", "ValidateSimpleModeGroupOperation"),
        ("BatchSetGroupRateMultipliers", "ValidateSimpleModeGroupOperation"),
        ("ClearGroupRPMOverrides", "ValidateSimpleModeGroupOperation"),
        ("ClearGroupRateMultipliers", "ValidateSimpleModeGroupOperation"),
        ("CreateCompositeRoute", "ValidateSimpleModeGroupOperation"),
        ("CreateGroup", "NormalizeGroupPlatform"),
        ("CreateGroup", "infraerrors.BadRequest"),
        ("CreateGroup", "infraerrors.BadRequest"),
        ("CreateGroup", "normalizeGroupModelAllowlist"),
        ("DeleteCompositeRoute", "ValidateSimpleModeGroupOperation"),
        ("DeleteGroupIfEmpty", "fmt.Errorf"),
        ("DeleteGroupIfEmpty", "s.emptyGroupDeleteRepo.DeleteCascadeIfEmpty"),
        ("DeleteGroupIfEmpty", "s.groupRepo.GetByID"),
        ("DeleteGroupIfEmpty", "s.validateSimpleModeGroupAccess"),
        ("GetGroup", "s.validateSimpleModeGroupAccess"),
        ("GetGroupRateMultipliers", "ValidateSimpleModeGroupOperation"),
        ("ListCompositeRoutes", "ValidateSimpleModeGroupOperation"),
        ("PreviewCompositeRoute", "ValidateSimpleModeGroupOperation"),
        ("UpdateCompositeRoute", "ValidateSimpleModeGroupOperation"),
        ("UpdateGroup", "NormalizeGroupPlatform"),
        ("UpdateGroup", "NormalizeGroupPlatform"),
        ("UpdateGroup", "infraerrors.BadRequest"),
        ("UpdateGroup", "infraerrors.BadRequest"),
        ("UpdateGroup", "normalizeGroupModelAllowlist"),
        ("UpdateGroup", "s.validateSimpleModeGroupAccess"),
        ("UpdateGroupSortOrders", "ValidateSimpleModeGroupOperation"),
        ("validateSimpleModeGroupAccess", "IsGroupBindableInSimpleMode"),
        ("validateSimpleModeGroupAccess", "infraerrors.BadRequest"),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/service/admin_group.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/service/admin_group.go"
    ],
    add=(
        (
            "BatchSetGroupRPMOverrides",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationRPMOverride); err != nil {",
        ),
        (
            "BatchSetGroupRateMultipliers",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationMultiplier); err != nil {",
        ),
        (
            "ClearGroupRPMOverrides",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationRPMOverride); err != nil {",
        ),
        (
            "ClearGroupRateMultipliers",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationMultiplier); err != nil {",
        ),
        (
            "CreateCompositeRoute",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {",
        ),
        ("CreateGroup", "if err != nil {"),
        ("CreateGroup", "if platform == PlatformComposite {"),
        ("CreateGroup", "if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple && platform == PlatformComposite {"),
        ("CreateGroup", "if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple {"),
        (
            "DeleteCompositeRoute",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {",
        ),
        ("GetGroup", "if err != nil {"),
        ("GetGroup", "if err := s.validateSimpleModeGroupAccess(group); err != nil {"),
        (
            "GetGroupRateMultipliers",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationMultiplier); err != nil {",
        ),
        (
            "ListCompositeRoutes",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {",
        ),
        (
            "PreviewCompositeRoute",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {",
        ),
        (
            "UpdateCompositeRoute",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {",
        ),
        ("UpdateGroup", "if NormalizeGroupPlatform(input.Platform) == PlatformComposite {"),
        ("UpdateGroup", "if err := s.validateSimpleModeGroupAccess(group); err != nil {"),
        ("UpdateGroup", "if input.ModelAllowlist != nil {"),
        ("UpdateGroup", "if normalizeErr != nil {"),
        ("UpdateGroup", "if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple && group.Platform == PlatformComposite {"),
        ("UpdateGroup", "if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple {"),
        (
            "UpdateGroupSortOrders",
            "if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationSort); err != nil {",
        ),
    ),
)

APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "frontend/src/views/admin/GroupsView.vue"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "frontend/src/views/admin/GroupsView.vue"
    ],
    add=(
        ("<template:@update:model-value>", "editCodexManifestConfig = $event"),
        ("<top-level>", "GROUP_PLATFORM_OPTIONS.filter"),
        ("<top-level>", "createCodexManifestDefaults"),
        ("<top-level>", "createModelAllowlistCandidatesTracker"),
        ("<top-level>", "loadCandidates"),
        ("<top-level>", "setModelsListCandidates"),
        ("authStore", "useAuthStore"),
        ("buildModelAllowlistConfig", "buildModelsListConfig"),
        ("closeEditModal", "createCodexManifestDefaults"),
        ("closeEditModal", "resetValidation"),
        ("handleCreateGroup", "buildModelAllowlistConfig"),
        ("handleCreateGroup", "createCodexManifestDefaults"),
        ("handleEdit", "adminAPI.accounts.getById"),
        ("handleEdit", "createCodexManifestDefaults"),
        ("handleUpdateGroup", "buildModelAllowlistConfig"),
        ("handleUpdateGroup", "createCodexManifestDefaults"),
        ("handleUpdateGroup", "validate"),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "frontend/src/views/admin/GroupsView.vue"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "frontend/src/views/admin/GroupsView.vue"
    ],
    add=(
        ("<top-level>", "if (!loadCandidates) {"),
        ("<top-level>", "v-if=\"!authStore.isSimpleMode && row.platform === 'composite'\""),
        ("<top-level>", "v-if=\"!authStore.isSimpleMode\""),
        ("<top-level>", "v-if=\"!authStore.isSimpleMode\""),
        ("<top-level>", "v-if=\"!authStore.isSimpleMode\""),
        ("<top-level>", "v-if=\"!authStore.isSimpleMode\""),
        ("<top-level>", "v-if=\"!authStore.isSimpleMode\""),
        ("<top-level>", "v-if=\"editForm.platform === 'openai' && editingGroup\""),
        ("handleEdit", "for (const accountID of editCodexManifestConfig.value.account_ids) {"),
        ("handleEdit", "if (account?.name) {"),
        ("handleEdit", "try {"),
        ("handleEdit", "} catch {"),
        ("handleUpdateGroup", "if ("),
    ),
)
APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "frontend/src/views/admin/groupModelAllowlist.ts"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "frontend/src/views/admin/groupModelAllowlist.ts"
    ],
    add=(
        ("<top-level>", "createModelsListState"),
        ("<top-level>", "map"),
        ("<top-level>", "normalizeModels"),
        ("<top-level>", "setModelsListCandidates"),
        ("<top-level>", "state.items.filter"),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "frontend/src/views/admin/groupModelAllowlist.ts"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "frontend/src/views/admin/groupModelAllowlist.ts"
    ],
    add=(
        ("<top-level>", "if (!entry) return 'empty'"),
        ("<top-level>", "if (entry.slice(0, -1).includes('*')) return 'invalid_wildcard'"),
        ("<top-level>", "if (state.items.some(item => item.id.toLowerCase() === entry.toLowerCase()) || state.savedModels.some(model => model.toLowerCase() === entry.toLowerCase())) return 'duplicate'"),
    ),
)

# Bind the remaining exact calls introduced by the v0.2.4 Vendor rewrite when
# the final (non-upgrade) gate compares the candidate against vendor-0.2.4.
# These are explicit approvals, not a wildcard waiver.
_v024_remaining_call_approvals = {
    "backend/internal/handler/gemini_v1beta_handler.go": (
        ("GeminiV1BetaListModels", "c.Data"),
        ("GeminiV1BetaListModels", "gemini.FallbackModelsList"),
        ("GeminiV1BetaListModels", "gemini.FallbackModelsList"),
        ("customGeminiModelsList", "append"),
        ("customGeminiModelsList", "gemini.FallbackModel"),
        ("customGeminiModelsList", "group.CustomModelsListEnabled"),
        ("filterUpstreamGeminiModelsBody", "allowlist.Allows"),
        ("filterUpstreamGeminiModelsBody", "append"),
        ("filterUpstreamGeminiModelsBody", "json.Marshal"),
        ("filterUpstreamGeminiModelsBody", "json.Marshal"),
        ("filterUpstreamGeminiModelsBody", "json.Unmarshal"),
        ("filterUpstreamGeminiModelsBody", "json.Unmarshal"),
        ("filterUpstreamGeminiModelsBody", "strings.TrimPrefix"),
    ),
    "backend/internal/handler/openai_codex_models_handler.go": (
        ("CodexModels", "c.Request.Context"),
        ("CodexModels", "service.FilterCodexModelsManifest"),
        ("CodexModels", "writeCodexModelsManifestResponse"),
        ("CodexModels", "writeCodexModelsManifestResponse"),
        ("CodexModels", "writeCodexModelsManifestResponse"),
        ("writeCodexModelsManifestResponse", "c.Data"),
        ("writeCodexModelsManifestResponse", "c.Header"),
        ("writeCodexModelsManifestResponse", "c.Status"),
        ("writeCodexModelsManifestResponse", "c.Writer.WriteHeaderNow"),
    ),
    "backend/internal/handler/openai_gateway_handler.go": (
        ("ResponsesWebSocket", "clearCyberPolicyTurnState"),
        ("ResponsesWebSocket", "closeOpenAIClientWS"),
        ("ResponsesWebSocket", "closeOpenAIClientWS"),
        ("ResponsesWebSocket", "service.NewOpenAIWSClientCloseError"),
        ("ResponsesWebSocket", "strings.TrimSpace"),
        ("ResponsesWebSocket", "strings.TrimSpace"),
        ("ResponsesWebSocket", "writeGroupModelBlockedWSError"),
        ("acquireImageGenerationSlot", "h.handleStreamingAwareError"),
    ),
    "backend/internal/service/admin_group.go": (
        ("CreateGroup", "normalizeGroupModelsListConfig"),
        ("DeleteGroup", "cancel"),
        ("DeleteGroup", "context.Background"),
        ("DeleteGroup", "context.WithTimeout"),
        ("DeleteGroup", "logger.LegacyPrintf"),
        ("DeleteGroup", "s.apiKeyRepo.ListKeysByGroupID"),
        ("DeleteGroup", "s.authCacheInvalidator.InvalidateAuthCacheByKey"),
        ("DeleteGroup", "s.billingCacheService.InvalidateSubscription"),
        ("DeleteGroup", "s.groupRepo.DeleteCascade"),
        ("UpdateGroup", "normalizeGroupModelsListConfig"),
    ),
    "backend/internal/service/grok_audio.go": (
        ("ProxyGrokRealtime", "firstNonEmpty"),
    ),
    "backend/internal/service/openai_gateway_chat_completions.go": (
        ("forwardAsChatCompletions", "enforceResolvedModelAccess"),
    ),
    "backend/internal/service/openai_gateway_scheduling.go": (
        ("openAICompatibleAccountEligibilityFailureReasonBeforeProfit", "modelAccessBlocksOpenAIAccount"),
    ),
    "frontend/src/views/admin/GroupsView.vue": (
        ("<template:@click>", "createForm.allow_messages_dispatch = !createForm.allow_messages_dispatch"),
        ("<template:@click>", "createForm.claude_code_only = !createForm.claude_code_only"),
        ("<template:@click>", "createForm.force_openai_fast = !createForm.force_openai_fast"),
        ("<template:@click>", "createForm.free_openai_fast = !createForm.free_openai_fast"),
        ("<template:@click>", "createForm.is_exclusive = !createForm.is_exclusive"),
        ("<template:@click>", "createForm.mcp_xml_inject = !createForm.mcp_xml_inject"),
        ("<template:@click>", "createForm.model_routing_enabled = !createForm.model_routing_enabled"),
        ("<template:@click>", "createForm.require_oauth_only = !createForm.require_oauth_only"),
        ("<template:@click>", "createForm.require_privacy_set = !createForm.require_privacy_set"),
        ("<template:@click>", "createModelsListState.enabled = !createModelsListState.enabled"),
        ("<template:@click>", "editForm.allow_messages_dispatch = !editForm.allow_messages_dispatch"),
        ("<template:@click>", "editForm.claude_code_only = !editForm.claude_code_only"),
        ("<template:@click>", "editForm.force_openai_fast = !editForm.force_openai_fast"),
        ("<template:@click>", "editForm.free_openai_fast = !editForm.free_openai_fast"),
        ("<template:@click>", "editForm.is_exclusive = !editForm.is_exclusive"),
        ("<template:@click>", "editForm.mcp_xml_inject = !editForm.mcp_xml_inject"),
        ("<template:@click>", "editForm.model_routing_enabled = !editForm.model_routing_enabled"),
        ("<template:@click>", "editForm.require_oauth_only = !editForm.require_oauth_only"),
        ("<template:@click>", "editForm.require_privacy_set = !editForm.require_privacy_set"),
        ("<template:@click>", "editModelsListState.enabled = !editModelsListState.enabled"),
        ("<top-level>", "createInitialModelsListState"),
        ("<top-level>", "createInitialModelsListState"),
        ("<top-level>", "createInitialModelsListState"),
        ("<top-level>", "basic.slice"),
        ("<top-level>", "basic.slice"),
        ("<top-level>", "createModelsListState.items.filter"),
        ("<top-level>", "editModelsListState.items.filter"),
        ("<top-level>", "invertModelsListSelection"),
        ("<top-level>", "invertModelsListSelection"),
        ("<top-level>", "loadModelsListCandidates"),
        ("<top-level>", "loadModelsListCandidates"),
        ("<top-level>", "loadModelsListCandidates"),
        ("<top-level>", "modelsListCandidatesTracker.isCurrent"),
        ("<top-level>", "modelsListCandidatesTracker.isCurrent"),
        ("<top-level>", "modelsListCandidatesTracker.next"),
        ("<top-level>", "moveCreateModelsListItem"),
        ("<top-level>", "moveCreateModelsListItem"),
        ("<top-level>", "moveEditModelsListItem"),
        ("<top-level>", "moveEditModelsListItem"),
        ("<top-level>", "resetModelsListState"),
        ("<top-level>", "resetModelsListState"),
        ("<top-level>", "selectAllModelsListItems"),
        ("<top-level>", "selectAllModelsListItems"),
        ("<top-level>", "setModelsListCandidates"),
        ("closeCreateModal", "resetModelsListState"),
        ("closeEditModal", "resetModelsListState"),
        ("handleEdit", "loadModelsListCandidates"),
        ("handleEdit", "resetModelsListState"),
        ("moveCreateModelsListItem", "moveModelsListItem"),
        ("moveEditModelsListItem", "moveModelsListItem"),
        ("openCreateModal", "loadModelsListCandidates"),
    ),
    "frontend/src/views/admin/groupModelAllowlist.ts": (
        ("invertModelsListSelection", "state.items.forEach"),
        ("moveModelAllowlistItem", "state.items.splice"),
        ("moveModelAllowlistItem", "state.items.splice"),
        ("selectAllModelsListItems", "state.items.forEach"),
        ("setModelAllowlistCandidates", "Set"),
        ("setModelAllowlistCandidates", "Set"),
        ("setModelAllowlistCandidates", "currentSelected.has"),
        ("setModelAllowlistCandidates", "map"),
        ("setModelAllowlistCandidates", "normalizeModels"),
        ("setModelAllowlistCandidates", "normalizeModels"),
        ("setModelAllowlistCandidates", "normalizedCandidates.includes"),
        ("setModelAllowlistCandidates", "savedSelected.has"),
        ("setModelAllowlistCandidates", "selectionOrder.map"),
        ("setModelAllowlistCandidates", "state.items.filter"),
        ("setModelAllowlistCandidates", "state.items.map"),
        ("toggleModelAllowlistItem", "state.items.find"),
        ("toggleModelsListItem", "state.items.find"),
    ),
}
for _path, _calls in _v024_remaining_call_approvals.items():
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[_path] = _reviewed_baseline_delta(
        APPROVED_DELEGATE_VIEW_CALL_DELTAS.get(_path, ()),
        add=_calls,
    )
    BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v024_vendor_commit, _path)] = _reviewed_baseline_delta(
        BASELINE_DELEGATE_VIEW_CALL_DELTAS.get(
            (_v024_vendor_commit, _path),
            APPROVED_DELEGATE_VIEW_CALL_DELTAS.get(_path, ()),
        ),
        add=_calls,
    )

APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/handler/gateway_web_search.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/gateway_web_search.go"
    ],
    add=(
        (
            "WebSearch",
            "if decision := h.checkSecurityAudit(c, reqLog, apiKey, subject, service.ContentModerationProtocolOpenAIChat, xai.DefaultTextModel, auditBody); decision != nil && !decision.AllowNextStage {",
        ),
        (
            "extractGrokWebSearchSources",
            "if item.Get(\"type\").String() == \"web_search_call\" {",
        ),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/handler/no_account_error.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/no_account_error.go"
    ],
    add=(
        ("classifyNoAccountErrorFromGin", "if c != nil {"),
        ("classifyNoAccountErrorFromGin", "if classification.LocalPolicyDenied {"),
        ("classifyNoAccountErrorFromGin", "} else if classification.ModelNotFound {"),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/handler/openai_codex_models_handler.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/openai_codex_models_handler.go"
    ],
    add=(
        ("CodexModels", "if !manifest.NotModified {"),
        ("CodexModels", "if c.Request.Context().Err() != nil {"),
        ("CodexModels", "if changed {"),
        ("CodexModels", "if configured {"),
        ("CodexModels", "if err != nil {"),
        ("CodexModels", "if err := h.gatewayService.MergeGroupConfiguredCodexModels(c.Request.Context(), apiKey.Group, manifest, manifestIfNoneMatch); err != nil {"),
        ("CodexModels", "if filterErr != nil {"),
        ("CodexModels", "if len(apiKey.Group.ModelsListConfig.BlockedModels) > 0 {"),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/handler/openai_gateway_handler.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/openai_gateway_handler.go"
    ],
    add=(
        ("Responses", "if channelMapping.Mapped {"),
        (
            "ResponsesWebSocket",
            "if channelMappingWS.Mapped && strings.TrimSpace(channelMappingWS.MappedModel) != \"\" {",
        ),
        ("ResponsesWebSocket", "if service.GetOpsCyberPolicy(c) != nil {"),
    ),
)

APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/service/admin_group.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/service/admin_group.go"
    ],
    add=(
        ("DeleteGroupIfEmpty", "if err != nil {"),
        ("DeleteGroupIfEmpty", "if err := s.validateSimpleModeGroupAccess(group); err != nil {"),
        ("DeleteGroupIfEmpty", "if s.emptyGroupDeleteRepo == nil {"),
        ("DeleteGroupIfEmpty", "if s.groupRepo != nil {"),
        ("UpdateGroup", "if input.ModelsListConfig != nil {"),
        (
            "compositeDefaultModelsListCandidateIDs",
            "for _, platform := range []string{PlatformAnthropic, PlatformGemini, PlatformOpenAI, PlatformAntigravity, PlatformGrok, PlatformKimi, PlatformZhipu, PlatformDeepseek, PlatformMiniMax, PlatformOpenCodeGo} {",
        ),
        (
            "compositeDefaultModelsListCandidateIDs",
            "for _, platform := range []string{PlatformAnthropic, PlatformGemini, PlatformOpenAI, PlatformAntigravity, PlatformGrok, PlatformKimi, PlatformZhipu, PlatformDeepseek} {",
        ),
    ),
)
APPROVED_DELEGATE_VIEW_CALL_DELTAS[
    "backend/internal/service/group_models_list.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/group_models_list.go"
    ],
    add=(
        ("normalizeGroupModelsListConfig", "append"),
        ("normalizeGroupModelsListConfig", "strings.TrimSpace"),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/service/openai_gateway_chat_completions.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/service/openai_gateway_chat_completions.go"
    ],
    add=(
        (
            "forwardAsChatCompletions",
            "if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {",
        ),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "backend/internal/service/openai_gateway_scheduling.go"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/service/openai_gateway_scheduling.go"
    ],
    add=(
        (
            "openAICompatibleAccountEligibilityFailureReasonBeforeProfit",
            "if modelAccessBlocksOpenAIAccount(ctx, account, requestedModel, requireCompact) {",
        ),
    ),
)
APPROVED_DELEGATE_VIEW_CONTROL[
    "frontend/src/views/admin/GroupsView.vue"
] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "frontend/src/views/admin/GroupsView.vue"
    ],
    add=(
        ("<top-level>", "<div v-if=\"copyAccountsGroupOptions.length > 0\">"),
        ("<top-level>", "<p v-if=\"createModelsListLoading\" class=\"text-xs text-gray-500 dark:text-gray-400\">"),
        ("<top-level>", "<p v-if=\"editModelsListLoading\" class=\"text-xs text-gray-500 dark:text-gray-400\">"),
        ("<top-level>", "if (!modelsListCandidatesTracker.isCurrent(requestID, request)) {"),
        ("<top-level>", "if (!modelsListCandidatesTracker.isCurrent(requestID, request)) {"),
        ("<top-level>", "if (!authStore.isSimpleMode) {"),
        ("<top-level>", "if (authStore.isSimpleMode) return basic;"),
        ("<top-level>", "if (modelsListCandidatesTracker.isCurrent(requestID, request)) {"),
        ("<top-level>", "v-else-if=\"createModelsListState.items.length === 0\""),
        ("<top-level>", "v-else-if=\"editModelsListState.items.length === 0\""),
        ("<top-level>", "v-for=\"(item, index) in createModelsListState.items\""),
        ("<top-level>", "v-for=\"(item, index) in editModelsListState.items\""),
        ("<top-level>", "v-if=\"!createModelsListLoading && createModelsListState.items.length > 0\""),
        ("<top-level>", "v-if=\"!editModelsListLoading && editModelsListState.items.length > 0\""),
        ("<top-level>", "v-if=\"createModelsListState.enabled\""),
        ("<top-level>", "v-if=\"editModelsListState.enabled\""),
    ),
)

BASELINE_DELEGATE_VIEW_ORCHESTRATION: dict[
    tuple[str, str], tuple[tuple[str, str], ...]
] = {
    (
        _v021_vendor_commit,
        "backend/internal/handler/gemini_v1beta_handler.go",
    ): _reviewed_baseline_delta(
        APPROVED_DELEGATE_VIEW_ORCHESTRATION[
            "backend/internal/handler/gemini_v1beta_handler.go"
        ],
        remove=((
            "customGeminiModelsList",
            "models = append(models, gemini.FallbackModel(modelID))",
        ),),
    ),
}
# Official v0.2.5 baseline-specific approvals. These are exact positive
# call/control-flow deltas from the immutable Vendor commit to the reviewed
# candidate tree; they keep direct upstream-sync validation fail-closed.
_v025_vendor_commit = "86f93c28ee34cc74b629dafb748bd5ac5ca8c5ea"
_v025_baseline_call_approvals: dict[str, tuple[tuple[str, str], ...]] = {
    'backend/internal/handler/admin/setting_handler.go': _approved_call_deltas(
        ('GetSettings', {
            'response.ErrorFrom': 1,
        }),
    ),
    'backend/internal/handler/admin/setting_handler_update.go': _approved_call_deltas(
        ('UpdateSettings', {
            'boolValueOrDefault': 1,
            'response.ErrorFrom': 1,
        }),
    ),
    'backend/internal/handler/admin/subscription_handler.go': _approved_call_deltas(
        ('<top-level>', {
            'AdminResetQuota': 1,
            'AdminResetQuotaIdempotent': 1,
            'const': 1,
        }),
        ('BulkResetQuota', {
            'adminActorScope': 1,
            'c.GetHeader': 1,
            'c.ShouldBindJSON': 1,
            'claimedAt.Add': 1,
            'err.Error': 1,
            'executeAdminIdempotentJSON': 1,
            'h.bulkResetService.ResetSelected': 1,
            'idempotencyexecution.FromContext': 1,
            'idempotencyexecution.New': 1,
            'response.BadRequest': 4,
            'response.ErrorFrom': 2,
            'service.DefaultWriteIdempotencyTTL': 1,
            'service.HashIdempotencyKey': 1,
            'service.NormalizeIdempotencyKey': 1,
            'strconv.Itoa': 1,
            'time.Now': 1,
        }),
        ('ListBulkResetQuotaCandidates', {
            'c.Request.Context': 1,
            'h.bulkResetService.ListCandidates': 1,
            'response.ErrorFrom': 1,
            'response.Success': 1,
        }),
        ('ResetQuota', {
            'adminActorScope': 1,
            'c.GetHeader': 1,
            'claimedAt.Add': 1,
            'dto.UserSubscriptionFromServiceAdmin': 1,
            'executeAdminIdempotentJSON': 1,
            'idempotencyexecution.FromContext': 1,
            'idempotencyexecution.New': 1,
            'resetter.AdminResetQuota': 1,
            'resetter.AdminResetQuotaIdempotent': 1,
            'response.ErrorFrom': 2,
            'service.DefaultWriteIdempotencyTTL': 1,
            'service.HashIdempotencyKey': 1,
            'service.NormalizeIdempotencyKey': 1,
            'time.Now': 1,
        }),
        ('UpdateCurrentCycleBulkResetEligibility', {
            'c.Param': 1,
            'c.Request.Context': 2,
            'c.ShouldBindJSON': 1,
            'dto.UserSubscriptionFromServiceAdmin': 1,
            'err.Error': 1,
            'h.bulkResetService.UpdateCurrentCycleManualEligibility': 1,
            'h.subscriptionService.GetByID': 1,
            'response.BadRequest': 2,
            'response.ErrorFrom': 2,
            'response.Success': 1,
            'strconv.ParseInt': 1,
        }),
    ),
    'backend/internal/handler/admin/system_handler.go': _approved_call_deltas(
        ('Rollback', {
            'response.Error': 1,
        }),
    ),
    'backend/internal/handler/api_key_handler.go': _approved_call_deltas(
        ('GetAvailableGroups', {
            'h.apiKeyService.GetAvailableGroupOptions': 1,
        }),
    ),
    'backend/internal/handler/auth_wechat_oauth.go': _approved_call_deltas(
        ('WeChatPaymentOAuthCallback', {
            'redirectOAuthError': 1,
            'strings.ToLower': 1,
            'strings.TrimSpace': 1,
        }),
        ('WeChatPaymentOAuthStart', {
            'ParseWeChatPaymentOAuthToken': 1,
            'c.Query': 2,
            'h.wechatPaymentResumeService': 1,
            'response.BadRequest': 1,
            'response.ErrorFrom': 1,
            'strings.ToLower': 1,
            'strings.TrimSpace': 2,
        }),
    ),
    'backend/internal/handler/batch_image_handler.go': _approved_call_deltas(
        ('batchImageError', {
            'c.JSON': 1,
            'service.GroupModelBlockedModel': 1,
            'service.IsGroupModelBlockedError': 1,
            'service.MarkOpsClientBusinessLimited': 1,
        }),
    ),
    'backend/internal/handler/channel_monitor_user_handler.go': _approved_call_deltas(
        ('<top-level>', {
            'Resolve': 1,
        }),
        ('List', {
            'c.Request.Context': 1,
            'h.groupRateResolver.Resolve': 1,
        }),
    ),
    'backend/internal/handler/gateway_handler.go': _approved_call_deltas(
        ('billingErrorDetails', {
            'pkgerrors.Message': 1,
            'pkgerrors.Reason': 1,
        }),
    ),
    'backend/internal/handler/gateway_handler_chat_completions.go': _approved_call_deltas(
        ('ChatCompletions', {
            'bindGroupModelAccessChannelMapping': 1,
            'c.Request.Context': 1,
            'c.Request.WithContext': 1,
            'service.ContextWithSelectionGroupModelAccess': 1,
        }),
    ),
    'backend/internal/handler/gateway_handler_responses.go': _approved_call_deltas(
        ('Responses', {
            'bindGroupModelAccessChannelMapping': 1,
            'c.Request.Context': 1,
            'c.Request.WithContext': 1,
            'service.ContextWithSelectionGroupModelAccess': 1,
        }),
    ),
    'backend/internal/handler/gateway_helper.go': _approved_call_deltas(
        ('bindGroupModelAccessChannelMapping', {
            'c.Request.Context': 1,
            'c.Request.WithContext': 1,
            'enforceGroupModelAccess': 1,
            'withGroupModelAccessChannelMapping': 1,
        }),
        ('bindGroupModelAccessFallbackModel', {
            'c.Request.Context': 1,
            'c.Request.WithContext': 1,
            'groupmodelaccess.WithFallbackModel': 1,
            'strings.TrimSpace': 1,
        }),
        ('enforceGroupModelAccess', {
            'c.Request.Context': 1,
            'groupmodelaccess.WriteBlockedResponse': 1,
            'service.CheckGroupModelAccess': 1,
            'service.MarkOpsClientBusinessLimited': 1,
        }),
        ('withGroupModelAccessChannelMapping', {
            'groupmodelaccess.WithRequestModel': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/handler/gateway_web_search.go': _approved_call_deltas(
        ('WebSearch', {
            'service.IsGroupModelBlockedError': 1,
        }),
        ('doGrokNativeWebSearch', {
            'account.GetMappedModel': 1,
            'enforceGroupModelAccess': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/handler/gemini_v1beta_handler.go': _approved_call_deltas(
        ('GeminiV1BetaGetModel', {
            'enforceGroupModelAccess': 1,
        }),
        ('GeminiV1BetaListModels', {
            'apiKey.Group.CustomModelsListEnabled': 2,
            'c.Data': 2,
            'c.Request.Context': 2,
            'customGeminiModelsList': 1,
            'filterAndWriteModels': 3,
            'gemini.FallbackModelsList': 2,
            'googleError': 3,
            'h.gatewayService.FilterGeminiModelsResponse': 2,
            'json.Marshal': 1,
        }),
        ('GeminiV1BetaModels', {
            'bindGroupModelAccessChannelMapping': 1,
            'c.Request.Context': 1,
            'c.Request.WithContext': 1,
            'service.ContextWithSelectionGroupModelAccess': 1,
        }),
        ('customGeminiModelsList', {
            'append': 1,
            'gemini.FallbackModel': 1,
            'group.CustomModelsListEnabled': 1,
        }),
        ('filterUpstreamGeminiModelsBody', {
            'strings.TrimPrefix': 1,
        }),
    ),
    'backend/internal/handler/image_task_handler.go': _approved_call_deltas(
        ('refreshGroupModelAccessBeforeRun', {
            'h.failTask': 4,
            'h.openAI.apiKeyService.GetByID': 1,
            'imageTaskErrorPayload': 3,
            'json.Marshal': 1,
            'middleware2.GetAPIKeyFromContext': 1,
            'service.BindGroupModelAccessRequest': 1,
            'service.IsGroupModelBlockedError': 1,
            'string': 1,
            'strings.TrimSpace': 1,
            'taskCtx.Request.Context': 1,
            'taskCtx.Set': 1,
        }),
        ('run', {
            'h.refreshGroupModelAccessBeforeRun': 1,
        }),
    ),
    'backend/internal/handler/no_account_error.go': _approved_call_deltas(
        ('classifyNoAccountErrorFromGin', {
            'service.MarkOpsClientBusinessLimited': 1,
        }),
    ),
    'backend/internal/handler/openai_alpha_search.go': _approved_call_deltas(
        ('AlphaSearch', {
            'bindGroupModelAccessChannelMapping': 1,
        }),
    ),
    'backend/internal/handler/openai_chat_completions.go': _approved_call_deltas(
        ('ChatCompletions', {
            'bindGroupModelAccessChannelMapping': 1,
        }),
    ),
    'backend/internal/handler/openai_codex_models_handler.go': _approved_call_deltas(
        ('CodexModels', {
            'c.Request.Context': 2,
            'h.errorResponse': 1,
            'service.FilterCodexModelsManifest': 2,
            'writeCodexModelsManifestResponse': 3,
        }),
        ('writeCodexModelsManifestResponse', {
            'c.Data': 1,
            'c.Header': 1,
            'c.Status': 1,
            'c.Writer.WriteHeaderNow': 1,
        }),
    ),
    'backend/internal/handler/openai_embeddings.go': _approved_call_deltas(
        ('Embeddings', {
            'bindGroupModelAccessChannelMapping': 1,
        }),
    ),
    'backend/internal/handler/openai_gateway_count_tokens.go': _approved_call_deltas(
        ('CountTokens', {
            'bindGroupModelAccessChannelMapping': 1,
            'bindGroupModelAccessFallbackModel': 1,
        }),
    ),
    'backend/internal/handler/openai_gateway_handler.go': _approved_call_deltas(
        ('Messages', {
            'bindGroupModelAccessChannelMapping': 1,
            'bindGroupModelAccessFallbackModel': 1,
        }),
        ('Responses', {
            'bindGroupModelAccessChannelMapping': 1,
        }),
        ('ResponsesWebSocket', {
            'apiKey.Group.ModelAllowlist.Allows': 2,
            'apiKey.Group.ModelAllowlistEnabled': 2,
            'c.Request.WithContext': 1,
            'classifyOpenAICompatibleNoAccountErrorFromGin': 2,
            'clearCyberPolicyTurnState': 1,
            'closeOpenAIClientWS': 6,
            'service.CheckGroupModelAccess': 4,
            'service.CheckOpenAIAccountModelAccess': 1,
            'service.GroupModelBlockedModel': 1,
            'service.MarkOpsClientBusinessLimited': 5,
            'service.NewOpenAIWSClientCloseError': 4,
            'strings.TrimSpace': 2,
            'withGroupModelAccessChannelMapping': 2,
            'writeGroupModelBlockedWSError': 8,
        }),
        ('acquireImageGenerationSlot', {
            'h.handleStreamingAwareError': 1,
        }),
        ('ensureForwardErrorResponse', {
            'c.Writer.WriteHeader': 1,
        }),
        ('rejectIfCyberSessionBlocked', {
            'c.Request.Context': 1,
            'h.contentModerationService.CyberPolicyGroupInScope': 1,
        }),
        ('writeGroupModelBlockedWSError', {
            'cancel': 1,
            'conn.Write': 1,
            'context.Background': 1,
            'context.WithTimeout': 1,
            'fmt.Sprintf': 1,
            'json.Marshal': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/handler/openai_images.go': _approved_call_deltas(
        ('Images', {
            'bindGroupModelAccessChannelMapping': 1,
        }),
    ),
    'backend/internal/handler/openai_live.go': _approved_call_deltas(
        ('Live', {
            'String': 1,
            'classifyNoAccountErrorFromGin': 1,
            'errors.Is': 1,
            'gjson.GetBytes': 1,
            'h.errorResponse': 2,
            'service.GroupModelBlockedModel': 1,
            'service.IsGroupModelBlockedError': 1,
            'service.MarkOpsClientBusinessLimited': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/handler/payment_handler.go': _approved_call_deltas(
        ('GetCheckoutInfo', {
            'h.configService.GetAvailableMethodOptions': 1,
            'h.paymentService.ListPlansForUser': 1,
            'middleware2.GetAuthSubjectFromContext': 1,
            'response.ErrorFrom': 2,
            'subscriptioninventory.IsSoldOut': 1,
        }),
        ('GetPlans', {
            'h.paymentService.ListPlansForUser': 1,
            'middleware2.GetAuthSubjectFromContext': 1,
            'subscriptioninventory.IsSoldOut': 1,
        }),
        ('applyWeChatPaymentResumeClaims', {
            'infraerrors.BadRequest': 3,
            'math.IsInf': 1,
            'math.IsNaN': 1,
            'paymentchannels.IsValidSelection': 1,
            'strings.EqualFold': 1,
            'strings.ToLower': 1,
            'strings.TrimSpace': 2,
        }),
    ),
    'backend/internal/handler/payment_webhook_handler.go': _approved_call_deltas(
        ('extractOutTradeNo', {
            'byte': 1,
            'json.Unmarshal': 1,
            'strings.TrimSpace': 1,
        }),
        ('handleNotify', {
            'c.String': 2,
            'strings.HasPrefix': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/payment/load_balancer.go': _approved_call_deltas(
        ('<top-level>', {
            'RevalidateSelection': 1,
            'SelectInstanceForNetwork': 1,
        }),
        ('LoadDailyUsage', {
            'Aggregate': 1,
            'GroupBy': 1,
            'Scan': 1,
            'Where': 1,
            'dbent.Sum': 1,
            'lb.db.PaymentOrder.Query': 1,
            'paymentorder.CreatedAtGTE': 1,
            'paymentorder.ProviderInstanceIDIn': 1,
            'paymentorder.StatusIn': 1,
            'startOfDay': 1,
            'time.Now': 1,
        }),
        ('LoadEnabledInstances', {
            'All': 1,
            'Where': 1,
            'append': 1,
            'dbent.Asc': 1,
            'fmt.Errorf': 1,
            'lb.db.PaymentProviderInstance.Query': 1,
            'lb.paymentInstanceRecord': 1,
            'paymentproviderinstance.Enabled': 1,
            'paymentproviderinstance.ProviderKey': 1,
            'query.Order': 1,
            'query.Where': 1,
        }),
        ('LoadInstance', {
            'dbent.IsNotFound': 1,
            'fmt.Errorf': 1,
            'lb.db.PaymentProviderInstance.Get': 1,
            'lb.paymentInstanceRecord': 1,
        }),
        ('NewDefaultLoadBalancer', {
            'paymentchannels.NewInstanceCoordinator': 1,
        }),
        ('RevalidateSelection', {
            'Revalidate': 1,
            'customSelectionFromPayment': 1,
            'lb.instanceCoordinator': 1,
        }),
        ('SelectInstance', {
            'Select': 1,
            'lb.instanceCoordinator': 1,
            'paymentSelectionFromCustom': 1,
            'slog.Info': 1,
            'string': 1,
            'wxpayJSAPIAppIDFromContext': 1,
        }),
        ('SelectInstanceForNetwork', {
            'Select': 1,
            'lb.instanceCoordinator': 1,
            'paymentSelectionFromCustom': 1,
            'slog.Info': 1,
            'slog.Warn': 1,
            'string': 1,
            'wxpayJSAPIAppIDFromContext': 1,
        }),
        ('instanceCoordinator', {
            'lb.coordinatorOnce.Do': 1,
            'paymentchannels.NewInstanceCoordinator': 1,
        }),
        ('paymentInstanceRecord', {
            'fmt.Errorf': 1,
            'lb.decryptConfig': 1,
        }),
    ),
    'backend/internal/payment/provider/easypay.go': _approved_call_deltas(
        ('CancelPayment', {
            'client.Cancel': 1,
            'e.apiBase': 1,
            'paymentchannels.IsBepusdtNativeConfig': 1,
            'paymentchannels.NewBepusdtClient': 1,
        }),
        ('CreatePayment', {
            'e.createBepusdtPayment': 1,
            'paymentchannels.IsBepusdtNativeConfig': 1,
        }),
        ('NewEasyPay', {
            'fmt.Errorf': 3,
            'paymentchannels.NormalizeEasyPayProtocol': 1,
            'paymentchannels.ParseBepusdtNetworks': 1,
            'strings.TrimSpace': 3,
        }),
        ('QueryOrder', {
            'client.Info': 1,
            'e.apiBase': 1,
            'fmt.Errorf': 2,
            'paymentchannels.IsBepusdtNativeConfig': 1,
            'paymentchannels.NewBepusdtClient': 1,
        }),
        ('Refund', {
            'fmt.Errorf': 1,
            'paymentchannels.IsBepusdtNativeConfig': 1,
        }),
        ('SupportedTypes', {
            'paymentchannels.IsBepusdtNativeConfig': 1,
        }),
        ('VerifyNotification', {
            'paymentchannels.IsBepusdtNativeConfig': 1,
            'paymentchannels.ParseBepusdtNotification': 1,
        }),
        ('createBepusdtPayment', {
            'client.CreateTransaction': 1,
            'e.apiBase': 1,
            'e.resolveURLs': 1,
            'fmt.Errorf': 2,
            'paymentchannels.BepusdtNetworkByCode': 1,
            'paymentchannels.NewBepusdtClient': 1,
            'paymentchannels.ValidateBepusdtPaymentNetwork': 1,
            'strconv.ParseFloat': 1,
            'strings.TrimSpace': 1,
        }),
        ('resolveCID', {
            'paymentchannels.ResolveEasyPayCID': 1,
        }),
    ),
    'backend/internal/server/middleware/api_key_auth.go': _approved_call_deltas(
        ('apiKeyAuthWithSubscription', {
            'bindAndEnforceGroupModelAccess': 2,
        }),
    ),
    'backend/internal/server/middleware/api_key_auth_google.go': _approved_call_deltas(
        ('APIKeyAuthWithSubscriptionGoogle', {
            'bindAndEnforceGroupModelAccess': 2,
        }),
    ),
    'backend/internal/server/routes/admin.go': _approved_call_deltas(
        ('registerAffiliateRoutes', {
            'affiliates.POST': 2,
        }),
        ('registerSubscriptionRoutes', {
            'subscriptions.GET': 1,
            'subscriptions.POST': 1,
            'subscriptions.PUT': 1,
        }),
    ),
    'backend/internal/server/routes/gateway.go': _approved_call_deltas(
        ('compositeGeminiTargetPlatformMiddleware', {
            'compositeMappedModelBlocked': 1,
        }),
        ('compositeMappedModelBlocked', {
            'c.Request.Context': 1,
            'groupmodelaccess.WriteBlockedResponse': 1,
            'service.CheckGroupModelAccess': 1,
            'service.MarkOpsClientBusinessLimited': 1,
        }),
        ('compositeRequestModelFromBody', {
            'bytes.NewReader': 1,
            'data.Bytes': 1,
            'data.ReadFrom': 1,
            'json.Unmarshal': 1,
            'mime.ParseMediaType': 1,
            'multipart.NewReader': 1,
            'r.NextPart': 1,
        }),
        ('compositeTargetPlatformMiddleware', {
            'compositeMappedModelBlocked': 1,
        }),
    ),
    'backend/internal/service/admin_group.go': _approved_call_deltas(
        ('AdminUpdateAPIKeyGroupID', {
            'fmt.Errorf': 1,
            's.apiKeyRepo.Update': 1,
            's.authCacheInvalidator.InvalidateAuthCacheByKey': 1,
            's.checkGroupMinimumBalanceForUser': 1,
        }),
        ('BatchSetGroupRPMOverrides', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('BatchSetGroupRateMultipliers', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('ClearGroupRPMOverrides', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('ClearGroupRateMultipliers', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('CreateCompositeRoute', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('CreateGroup', {
            'infraerrors.BadRequest': 2,
            'math.IsInf': 1,
            'math.IsNaN': 1,
            'normalizeGroupModelsListConfig': 1,
        }),
        ('DeleteCompositeRoute', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('DeleteGroup', {
            'cancel': 1,
            'context.Background': 1,
            'context.WithTimeout': 1,
            'logger.LegacyPrintf': 1,
            's.apiKeyRepo.ListKeysByGroupID': 1,
            's.authCacheInvalidator.InvalidateAuthCacheByKey': 1,
            's.billingCacheService.InvalidateSubscription': 1,
            's.groupRepo.DeleteCascade': 1,
        }),
        ('DeleteGroupIfEmpty', {
            'fmt.Errorf': 1,
            's.emptyGroupDeleteRepo.DeleteCascadeIfEmpty': 1,
            's.groupRepo.GetByID': 1,
            's.validateSimpleModeGroupAccess': 1,
        }),
        ('GetGroupModelsListCandidates', {
            'addCandidate': 11,
            'containsInt64': 1,
            'normalizeOpenAIMessagesDispatchModelConfig': 1,
            's.channelRepo.ListAll': 1,
            's.compositeRouteRepo.ListByGroup': 1,
        }),
        ('GetGroupRateMultipliers', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('ListCompositeRoutes', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('PreviewCompositeRoute', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('ReplaceUserGroup', {
            's.checkGroupMinimumBalanceForUser': 1,
        }),
        ('UpdateCompositeRoute', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('UpdateGroup', {
            'NormalizeGroupPlatform': 2,
            'infraerrors.BadRequest': 2,
            'math.IsInf': 1,
            'math.IsNaN': 1,
            'normalizeGroupModelsListConfig': 1,
        }),
        ('UpdateGroupSortOrders', {
            'ValidateSimpleModeGroupOperation': 1,
        }),
        ('checkGroupMinimumBalanceForUser', {
            'groupaccess.CheckMinimumBalance': 1,
            'infraerrors.InternalServer': 1,
            's.userRepo.GetByID': 1,
        }),
    ),
    'backend/internal/service/antigravity_gateway_claude.go': _approved_call_deltas(
        ('Forward', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/antigravity_gateway_compat.go': _approved_call_deltas(
        ('prepareAntigravityCompatCall', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/antigravity_gateway_gemini.go': _approved_call_deltas(
        ('ForwardGemini', {
            'enforceResolvedModelAccess': 2,
        }),
    ),
    'backend/internal/service/antigravity_gateway_upstream.go': _approved_call_deltas(
        ('ForwardUpstream', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/api_key_service.go': _approved_call_deltas(
        ('Create', {
            'groupaccess.CheckMinimumBalance': 1,
        }),
        ('GetAvailableGroupOptions', {
            'append': 1,
            'groupaccess.EvaluateMinimumBalance': 1,
            's.availableGroupsForUser': 1,
        }),
        ('GetAvailableGroups', {
            's.availableGroupsForUser': 1,
        }),
        ('Update', {
            'groupaccess.CheckMinimumBalance': 1,
        }),
        ('availableGroupsForUser', {
            'append': 1,
            'fmt.Errorf': 3,
            's.canUserBindGroupInternal': 1,
            's.groupRepo.ListActive': 1,
            's.userRepo.GetByID': 1,
            's.userSubRepo.ListActiveByUserID': 1,
        }),
    ),
    'backend/internal/service/batch_image_public.go': _approved_call_deltas(
        ('ListModels', {
            'WithCurrentGroupModelAccess': 1,
            'modelAccessBlocksGatewayAccount': 1,
        }),
        ('Submit', {
            'CheckGroupModelAccess': 2,
            'ErrBillingServiceUnavailable.WithCause': 1,
            'WithCurrentGroupModelAccess': 2,
            'enforceResolvedModelAccess': 1,
            'groupaccess.CheckMinimumBalance': 1,
            'hbCancel': 1,
            'policyErr.Error': 1,
            'resolveGatewayAccountModelForAccess': 1,
            's.Repo.RecordBatchImageJobSubmitFailure': 1,
            's.UserRepo.GetByID': 1,
            's.ensureGroupAllowsBatchImage': 1,
            's.hidePreUpstreamSubmitFailure': 1,
            's.releaseFailedSubmitHold': 1,
            'sanitizeBatchImagePublicMessage': 1,
        }),
        ('selectProviderAndAccount', {
            'CheckGatewayAccountModelAccess': 1,
        }),
    ),
    'backend/internal/service/billing_cache_service.go': _approved_call_deltas(
        ('<top-level>', {
            'GetGroupByIDForMinimumBalance': 1,
        }),
        ('CheckBillingEligibility', {
            's.checkCustomMinimumBalanceEligibility': 1,
        }),
        ('LoadCurrentBalance', {
            'a.service.getUserBalanceFromDB': 1,
        }),
        ('LoadMinimumBalanceGroup', {
            'a.loader.GetGroupByIDForMinimumBalance': 1,
            'minimumBalanceGroupSnapshot': 1,
        }),
        ('checkCustomMinimumBalanceEligibility', {
            'ErrBillingServiceUnavailable.WithCause': 1,
            'IsClaudeCodeClient': 1,
            'checker.Check': 1,
            'ctx.Value': 1,
            'errors.As': 1,
            'errors.Is': 1,
            'groupaccess.NewEligibilityChecker': 1,
            'logger.LegacyPrintf': 1,
            'minimumBalanceGroupSnapshot': 1,
        }),
    ),
    'backend/internal/service/channel_monitor_service.go': _approved_call_deltas(
        ('Create', {
            'cloneFloat64Pointer': 1,
            'normalizeGroupRateDisplayTemplate': 1,
        }),
        ('Duplicate', {
            'cloneFloat64Pointer': 1,
        }),
        ('applyMonitorUpdate', {
            'cloneFloat64Pointer': 1,
            'normalizeGroupRateDisplayTemplate': 1,
            'validateGroupRateDisplayTemplate': 1,
            'validateGroupRateOverride': 1,
        }),
        ('normalizeGroupRateDisplayTemplate', {
            'channelmonitorratedisplay.NormalizeTemplate': 1,
        }),
        ('validateCreateParams', {
            'validateGroupRateDisplayTemplate': 1,
            'validateGroupRateOverride': 1,
        }),
        ('validateGroupRateDisplayTemplate', {
            'channelmonitorratedisplay.NormalizeTemplate': 1,
        }),
        ('validateGroupRateOverride', {
            'channelmonitorratedisplay.ValidOverride': 1,
        }),
    ),
    'backend/internal/service/content_moderation.go': _approved_call_deltas(
        ('Check', {
            'applyCustomContentModerationKeywordExcerpt': 1,
            'cfg.includesAPIAuditGroup': 1,
            'content.ExcerptText': 1,
            'contentModerationLogGroupID': 1,
            's.recordPreBlockSyncMetric': 1,
            'slog.Info': 1,
        }),
        ('RecordCyberPolicyEvent', {
            's.tryRecordCustomCyberPolicyEvent': 1,
        }),
        ('UpdateConfig', {
            'cloneContentModerationConfig': 1,
            'cloneContentModerationUserBanThresholdOverrides': 1,
            'infraerrors.BadRequest': 1,
            'normalizeContentModerationAPIAuditScope': 1,
            's.reconcileDeletedContentModerationGroups': 1,
            'validateContentModerationAPIAuditBanThreshold': 1,
        }),
        ('applyFlaggedAccountSideEffects', {
            'contentModerationNotificationConfigForBanEvaluation': 1,
            's.countFlaggedByUserSince': 1,
            's.evaluateContentModerationBanRules': 1,
            'slog.Warn': 1,
        }),
        ('cloneContentModerationConfig', {
            'cloneContentModerationUserBanThresholdOverrides': 1,
            'normalizeContentModerationAPIAuditScope': 1,
        }),
        ('configView', {
            'cloneContentModerationUserBanThresholdOverrides': 1,
            'normalizeContentModerationAPIAuditScope': 1,
        }),
        ('defaultContentModerationConfig', {
            'defaultContentModerationAPIAuditScope': 1,
        }),
        ('normalize', {
            'cloneContentModerationUserBanThresholdOverrides': 1,
            'normalizeContentModerationAPIAuditScope': 1,
            'validateContentModerationAPIAuditBanThreshold': 1,
        }),
        ('parseContentModerationConfig', {
            'byte': 1,
            'json.Unmarshal': 1,
        }),
        ('persistContentModerationLog', {
            'effectiveContentModerationConfigForUser': 1,
        }),
        ('sendCyberPolicyEmail', {
            'contentModerationEmailVariables': 1,
        }),
        ('validateConfig', {
            'err.Error': 2,
            'fmt.Sprintf': 1,
            'infraerrors.BadRequest': 4,
            's.groupRepo.GetByIDLite': 1,
            'validateContentModerationAPIAuditBanThreshold': 1,
            'validateContentModerationAPIAuditScope': 1,
            'validateContentModerationUserBanThresholdOverrides': 1,
        }),
        ('worker', {
            'cfg.includesAPIAuditGroup': 1,
            's.loadRuntimeSnapshot': 1,
        }),
    ),
    'backend/internal/service/gateway_bedrock.go': _approved_call_deltas(
        ('forwardBedrock', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/gateway_count_tokens.go': _approved_call_deltas(
        ('ForwardCountTokens', {
            'enforceResolvedModelAccess': 1,
            'resolveGatewayAccountModelForAccess': 1,
        }),
    ),
    'backend/internal/service/gateway_forward.go': _approved_call_deltas(
        ('Forward', {
            'enforceResolvedModelAccess': 1,
            'resolveGatewayAccountModelForAccess': 1,
        }),
    ),
    'backend/internal/service/gateway_forward_as_chat_completions.go': _approved_call_deltas(
        ('ForwardAsChatCompletions', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/gateway_forward_as_responses.go': _approved_call_deltas(
        ('ForwardAsResponses', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/gateway_model_availability.go': _approved_call_deltas(
        ('DiagnoseModelAvailabilityForPlatform', {
            'groupmodelaccess.WithPolicy': 1,
            'modelAccessBlocksGatewayAccount': 1,
            's.isModelSupportedByAccountWithContext': 1,
        }),
        ('FilterGeminiModelsResponse', {
            'append': 3,
            'json.Marshal': 2,
            'json.Unmarshal': 4,
            's.FilterModelsByGroupAccess': 1,
            'strings.TrimPrefix': 4,
            'strings.TrimSpace': 5,
        }),
        ('FilterModelsByGroupAccess', {
            'append': 1,
            'group.ResolveMessagesDispatchModel': 1,
            'groupmodelaccess.FromContext': 1,
            'groupmodelaccess.WithFallbackModel': 1,
            'groupmodelaccess.WithRequestModel': 2,
            'policy.Blocks': 1,
            'policy.Empty': 1,
            's.DiagnoseModelAvailabilityForPlatform': 1,
            's.ResolveChannelMappingAndRestrict': 1,
            's.resolveCompositeRouteDecision': 1,
            's.resolveGroupByID': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/service/gateway_scheduling.go': _approved_call_deltas(
        ('isModelSupportedByAccountWithContext', {
            'modelAccessBlocksGatewayAccount': 1,
        }),
        ('modelAccessBlocksGatewayAccount', {
            'Empty': 1,
            'groupmodelaccess.BlocksContext': 1,
            'groupmodelaccess.FromContext': 1,
            'resolveGatewayAccountModelForAccess': 1,
        }),
        ('newSelectionResult', {
            'attachSelectionGroupModelAccess': 1,
        }),
        ('resolveGatewayAccountModelForAccess', {
            'ResolveBedrockModelID': 1,
            'ThinkingEnabledFromContext': 1,
            'account.GetMappedModel': 1,
            'account.IsBedrock': 1,
            'account.IsOpenAICompatible': 1,
            'account.ResolveMappedModel': 1,
            'applyThinkingModelSuffix': 1,
            'claude.NormalizeModelID': 2,
            'groupmodelaccess.RequestModel': 1,
            'mapAntigravityModel': 1,
            'normalizeVertexAnthropicModelID': 1,
            'resolveOpenAIAccountModelForAccess': 1,
            'strings.TrimSpace': 1,
        }),
        ('withGroupContext', {
            'groupmodelaccess.WithAdditionalModels': 1,
        }),
    ),
    'backend/internal/service/gemini_chat_completions_compat_service.go': _approved_call_deltas(
        ('forwardClaudeBodyAsChatCompletions', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/gemini_messages_compat_service.go': _approved_call_deltas(
        ('Forward', {
            'enforceResolvedModelAccess': 1,
        }),
        ('ForwardNative', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/grok_audio.go': _approved_call_deltas(
        ('ForwardGrokVoice', {
            'String': 1,
            'account.GetMappedModel': 1,
            'enforceResolvedModelAccess': 1,
            'gjson.GetBytes': 1,
            'strings.TrimSpace': 2,
        }),
        ('ProxyGrokRealtime', {
            'account.GetMappedModel': 1,
            'enforceResolvedModelAccess': 1,
            'firstNonEmpty': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/service/grok_media.go': _approved_call_deltas(
        ('ForwardGrokMedia', {
            'endpoint.RequiresRequestBody': 1,
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/group_models_list.go': _approved_call_deltas(
        ('<top-level>', {
            'import': 1,
        }),
        ('BlocksModel', {
            'groupmodelaccess.Blocks': 1,
        }),
        ('normalizeGroupModelsListConfig', {
            'append': 1,
            'groupmodelaccess.Normalize': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/service/idempotency.go': _approved_call_deltas(
        ('Execute', {
            'idempotencyexecution.New': 1,
            'idempotencyexecution.WithContext': 1,
        }),
    ),
    'backend/internal/service/openai_alpha_search.go': _approved_call_deltas(
        ('ForwardAlphaSearch', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_embeddings.go': _approved_call_deltas(
        ('ForwardEmbeddings', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_chat_completions.go': _approved_call_deltas(
        ('forwardAsChatCompletions', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_chat_completions_raw.go': _approved_call_deltas(
        ('forwardAsRawChatCompletions', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_count_tokens.go': _approved_call_deltas(
        ('ForwardCountTokensAsAnthropic', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_forward.go': _approved_call_deltas(
        ('Forward', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_grok.go': _approved_call_deltas(
        ('forwardGrokResponses', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_messages.go': _approved_call_deltas(
        ('ForwardAsAnthropic', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_messages_chat_fallback.go': _approved_call_deltas(
        ('forwardAnthropicViaRawChatCompletions', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_model_availability.go': _approved_call_deltas(
        ('DiagnoseModelAvailabilityForPlatform', {
            'modelAccessBlocksOpenAIAccount': 1,
        }),
    ),
    'backend/internal/service/openai_gateway_scheduling.go': _approved_call_deltas(
        ('modelAccessBlocksOpenAIAccount', {
            'CheckOpenAIAccountModelAccess': 1,
            'Empty': 1,
            'groupmodelaccess.FromContext': 1,
        }),
        ('openAICompatibleAccountEligibilityFailureReasonBeforeProfit', {
            'modelAccessBlocksOpenAIAccount': 1,
        }),
        ('resolveOpenAIAccountModelForAccess', {
            'groupmodelaccess.FallbackModel': 1,
            'groupmodelaccess.RequestModel': 1,
            'normalizeOpenAIModelForUpstream': 1,
            'resolveOpenAICompactForwardModel': 1,
            'resolveOpenAIForwardModel': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/service/openai_images.go': _approved_call_deltas(
        ('forwardOpenAIImagesAPIKey', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_images_responses.go': _approved_call_deltas(
        ('forwardOpenAIImagesOAuth', {
            'enforceResolvedModelAccess': 1,
        }),
    ),
    'backend/internal/service/openai_live.go': _approved_call_deltas(
        ('CreateLiveCall', {
            'CheckGroupModelAccess': 1,
            'CheckOpenAIAccountModelAccess': 1,
            'liveRequestModel': 1,
            'selection.ReleaseFunc': 1,
        }),
        ('createUpstreamLiveCall', {
            'String': 1,
            'enforceResolvedModelAccess': 1,
            'gjson.GetBytes': 1,
            'liveRequestModel': 1,
            'resolveOpenAIAccountModelForAccess': 1,
            's.ReplaceModelInBody': 1,
            'strings.TrimSpace': 1,
        }),
        ('liveRequestModel', {
            'String': 1,
            'gjson.GetBytes': 1,
            'strings.TrimSpace': 1,
        }),
    ),
    'backend/internal/service/payment_config_limits.go': _approved_call_deltas(
        ('GetAvailableMethodOptions', {
            'All': 1,
            'BuildOptions': 1,
            'Where': 1,
            'fmt.Errorf': 1,
            'paymentproviderinstance.EnabledEQ': 1,
            's.entClient.PaymentProviderInstance.Query': 1,
            's.pcPaymentProviderRecords': 1,
        }),
        ('HasConfiguredProviderPaymentType', {
            'All': 1,
            'HasConfiguredSelection': 1,
            'NormalizeVisibleMethod': 1,
            'fmt.Errorf': 1,
            's.entClient.PaymentProviderInstance.Query': 1,
            's.pcPaymentProviderRecords': 1,
            'strings.ToLower': 1,
            'strings.TrimSpace': 1,
        }),
        ('ValidateMethodProviderCurrencyConsistency', {
            'All': 1,
            'NormalizeVisibleMethod': 1,
            'ValidateCurrency': 1,
            'Where': 1,
            'WithMetadata': 1,
            'fmt.Errorf': 1,
            'infraerrors.ServiceUnavailable': 1,
            'paymentproviderinstance.EnabledEQ': 1,
            's.ValidateMethodCurrencyConsistency': 1,
            's.entClient.PaymentProviderInstance.Query': 1,
            's.pcPaymentProviderRecords': 1,
            'strings.ToLower': 1,
            'strings.TrimSpace': 1,
        }),
        ('pcAggregateMethodDisplayName', {
            'append': 1,
            'paymentchannels.AggregateDisplayName': 1,
        }),
        ('pcPaymentProviderRecords', {
            'append': 1,
            'int64': 1,
            'paymentProviderConfigCurrency': 1,
            's.decryptConfig': 1,
        }),
    ),
    'backend/internal/service/payment_config_plans.go': _approved_call_deltas(
        ('CreatePlan', {
            'SetAllowBulkQuotaReset': 1,
            'SetAllowExistingUserRenewal': 1,
            'SetNillableRemainingQuantity': 1,
            'SetRenewalGraceDays': 1,
            'SetSoldOutAction': 1,
            'subscriptioninventory.NormalizeSoldOutAction': 1,
            'subscriptioninventory.ValidateConfiguredQuantity': 1,
            'subscriptioninventory.ValidateRenewalGraceDays': 1,
        }),
        ('ListPlansForSale', {
            'subscriptioninventory.ListPlansForSale': 1,
        }),
        ('UpdatePlan', {
            'subscriptioninventory.UpdateAdminPlan': 1,
        }),
        ('validatePlanPatch', {
            'subscriptioninventory.ValidateRenewalGraceDays': 1,
            'subscriptioninventory.ValidateSoldOutActionPatch': 1,
        }),
    ),
    'backend/internal/service/payment_config_providers.go': _approved_call_deltas(
        ('CreateProviderInstance', {
            'validateEasyPayNativeInstance': 1,
        }),
        ('UpdateProviderInstance', {
            'validateEasyPayNativeInstance': 1,
        }),
        ('validateEasyPayCustomMethods', {
            'err.Error': 1,
            'infraerrors.BadRequest': 3,
            'paymentchannels.ClassifyEasyPayCustomType': 1,
            'paymentchannels.NormalizeEasyPayProtocol': 1,
            'strings.EqualFold': 1,
            'strings.TrimSpace': 1,
        }),
        ('validateEasyPayNativeInstance', {
            'err.Error': 1,
            'infraerrors.BadRequest': 1,
            'paymentchannels.ValidateBepusdtProviderMode': 1,
        }),
    ),
    'backend/internal/service/payment_config_service.go': _approved_call_deltas(
        ('GetPaymentConfig', {
            'fmt.Errorf': 1,
            'paymentchannels.ParseChannelSettings': 1,
        }),
        ('UpdatePaymentConfig', {
            'err.Error': 1,
            'infraerrors.BadRequest': 1,
            'paymentchannels.SerializeChannelSettings': 1,
        }),
    ),
    'backend/internal/service/payment_fulfillment.go': _approved_call_deltas(
        ('applyAffiliateRebateForOrder', {
            's.affiliateService.AccrueInviteRebateForPaymentOrder': 1,
        }),
        ('ensurePaymentSubscriptionAssigned', {
            'fmt.Errorf': 1,
            'strconv.FormatInt': 1,
            'subscriptioninventory.ConsumeForFulfillment': 1,
        }),
    ),
    'backend/internal/service/payment_order.go': _approved_call_deltas(
        ('BuildWeChatOAuth', {
            'loader.service.buildWeChatOAuthRequiredResponse': 1,
        }),
        ('CalculatePayAmount', {
            'calculateCreateOrderPayAmountForOrderType': 1,
        }),
        ('CreateOrder', {
            'Prepare': 1,
            'buildOrderOAuthResponse': 1,
            'customOrderPreparationRequest': 1,
            'infraerrors.BadRequest': 1,
            'paymentSelectionFromOrder': 1,
            'paymentchannels.NewOrderCoordinator': 1,
            'slog.Error': 1,
            'strings.ToLower': 1,
            'strings.TrimSpace': 1,
            'subscriptioninventory.TransitionPendingOrderAndRelease': 1,
        }),
        ('HasConfiguredSelection', {
            'loader.service.configService.HasConfiguredProviderPaymentType': 1,
        }),
        ('LoadMethodCurrency', {
            'loader.service.configService.ValidateMethodProviderCurrencyConsistency': 1,
        }),
        ('LoadWeChatOAuthAppID', {
            'loader.service.getWeChatPaymentOAuthCredential': 1,
        }),
        ('RevalidateOrderInstance', {
            'loader.service.loadBalancer.RevalidateSelection': 1,
            'paymentSelectionFromOrder': 1,
        }),
        ('SelectOrderInstance', {
            'customOrderSelection': 1,
            'loader.service.loadBalancer.SelectInstance': 2,
            'networkAware.SelectInstanceForNetwork': 1,
            'payment.Strategy': 1,
            'payment.WithWxpayJSAPIAppID': 1,
            'strings.TrimSpace': 1,
        }),
        ('UsesOfficialWeChatVisibleMethod', {
            'loader.service.usesOfficialWxpayVisibleMethod': 1,
        }),
        ('ValidatePayAmountCurrency', {
            'paymentSelectionFromOrder': 1,
            'validateSelectedCreateOrderAmountCurrency': 1,
        }),
        ('buildPaymentOrderProviderSnapshot', {
            'paymentchannels.BepusdtNetworkByCode': 1,
            'paymentchannels.NormalizeEasyPayProtocol': 1,
            'strings.TrimSpace': 1,
        }),
        ('buildWeChatOAuthRequiredResponse', {
            'CreateWeChatPaymentOAuthToken': 1,
            'fmt.Errorf': 1,
            's.paymentResume': 1,
            'strconv.FormatFloat': 1,
        }),
        ('buildWeChatPaymentOAuthStartURL', {
            'q.Set': 2,
            'strings.TrimSpace': 2,
        }),
        ('createOrderInTx', {
            'SetPlanInventoryState': 1,
            'subscriptioninventory.PrepareOrderInventory': 1,
            'time.Now': 1,
            'tx.Client': 1,
        }),
        ('invokeProvider', {
            'RevalidateBeforeProvider': 1,
            'customOrderSelection': 1,
            'int64': 1,
            'paymentchannels.NewOrderCoordinator': 1,
        }),
        ('validateSubOrder', {
            'subscriptioninventory.AuthorizePlanForOrder': 1,
            'time.Now': 1,
        }),
    ),
    'backend/internal/service/payment_refund.go': _approved_call_deltas(
        ('ExecuteRefund', {
            's.subscriptionSvc.AdjustSubscriptionForRefund': 1,
        }),
        ('RollbackRefund', {
            's.subscriptionSvc.RestoreSubscriptionTermAfterRefund': 1,
        }),
        ('applyRefundFinalDeduction', {
            's.subscriptionSvc.FinalizeSubscriptionRefundDeduction': 1,
        }),
    ),
    'backend/internal/service/payment_resume_service.go': _approved_call_deltas(
        ('CreateWeChatPaymentOAuthToken', {
            'paymentchannels.PrepareWeChatOAuthClaims': 1,
            's.createSignedToken': 1,
            's.ensureSigningKey': 1,
            'time.Now': 1,
        }),
        ('CreateWeChatPaymentResumeToken', {
            'paymentchannels.PrepareWeChatResumeClaims': 1,
        }),
        ('ParseWeChatPaymentOAuthToken', {
            'err.Error': 1,
            'infraerrors.BadRequest': 3,
            'paymentchannels.ValidateWeChatOAuthClaims': 1,
            's.ensureSigningKey': 1,
            's.parseSignedToken': 1,
            'validatePaymentResumeExpiry': 1,
        }),
        ('ParseWeChatPaymentResumeToken', {
            'err.Error': 1,
            'paymentchannels.ValidateWeChatResumeClaims': 1,
        }),
        ('RevalidateSelection', {
            'lb.inner.RevalidateSelection': 1,
        }),
        ('SelectInstanceForNetwork', {
            'NormalizeVisibleMethod': 1,
            'fmt.Errorf': 1,
            'lb.configService.resolveEnabledVisibleMethodInstance': 1,
            'lb.inner.SelectInstance': 2,
            'networkAware.SelectInstanceForNetwork': 2,
        }),
    ),
    'backend/internal/service/subscription_service.go': _approved_call_deltas(
        ('AdjustSubscriptionForRefund', {
            'infraerrors.InternalServer': 1,
            'repo.AdjustTerm': 1,
            's.invalidateAdjustedSubscriptionCache': 1,
            's.now': 1,
        }),
        ('AdminResetQuota', {
            'repo.ResetQuota': 1,
            's.invalidateSubscriptionCaches': 1,
            's.now': 1,
        }),
        ('AdminResetQuotaIdempotent', {
            'infraerrors.InternalServer': 1,
            'repo.ResetQuota': 1,
            's.invalidateSubscriptionCaches': 1,
            's.now': 1,
        }),
        ('AdminResetQuotaIfBulkEligible', {
            'infraerrors.InternalServer': 1,
            'repo.ResetQuotaIfBulkEligible': 1,
            's.invalidateSubscriptionCaches': 1,
            's.now': 1,
        }),
        ('EnsureWindowMaintenance', {
            'repo.EnsureWindowMaintenance': 1,
            's.now': 1,
        }),
        ('ExtendSubscription', {
            'repo.AdjustTerm': 1,
            's.invalidateAdjustedSubscriptionCache': 1,
            's.now': 1,
        }),
        ('FinalizeSubscriptionRefundDeduction', {
            'errors.Is': 1,
            'infraerrors.InternalServer': 1,
            'repo.AdjustTerm': 1,
            's.invalidateAdjustedSubscriptionCache': 1,
            's.now': 1,
        }),
        ('InvalidateSubscriptionCachesAfterCycleMutation', {
            's.invalidateSubscriptionCaches': 1,
        }),
        ('RestoreSubscriptionTermAfterRefund', {
            'infraerrors.InternalServer': 1,
            'repo.RestoreTermSnapshotExact': 1,
            's.invalidateAdjustedSubscriptionCache': 1,
        }),
        ('ValidateAndCheckLimits', {
            'subscriptionquota.NeedsAdvance': 1,
        }),
        ('invalidateAdjustedSubscriptionCache', {
            'cancel': 1,
            'context.Background': 1,
            'context.WithTimeout': 1,
            's.InvalidateSubCache': 1,
            's.billingCacheService.InvalidateSubscription': 1,
        }),
        ('normalizeExpiredWindowsAt', {
            'subscriptionquota.NeedsAdvance': 1,
        }),
        ('updateExistingSubscriptionTerm', {
            'repo.RenewExistingTerm': 1,
            's.now': 1,
            'time.Now': 1,
        }),
    ),
    'frontend/src/components/admin/monitor/MonitorFormDialog.vue': _approved_call_deltas(
        ('<top-level>', {
            'createEmptyMonitorGroupRateFormState': 1,
            'ref': 1,
            't': 1,
        }),
        ('buildPayload', {
            'buildMonitorGroupRateCreateFields': 1,
        }),
        ('handleSubmit', {
            'appStore.showError': 1,
            'buildMonitorGroupRateUpdateFields': 1,
            't': 1,
            'validateMonitorGroupRateForm': 1,
        }),
        ('loadFromMonitor', {
            'monitorGroupRateFormStateFromSource': 1,
        }),
        ('resetForm', {
            'createEmptyMonitorGroupRateFormState': 1,
        }),
    ),
    'frontend/src/components/common/DataTable.vue': _approved_call_deltas(
        ('<top-level>', {
            'filter': 1,
            'isRowSelectable': 3,
            'map': 1,
            'props.rowSelectable': 1,
        }),
        ('toggleRowSelection', {
            'isRowSelectable': 1,
        }),
    ),
    'frontend/src/components/payment/AmountInput.vue': _approved_call_deltas(
        ('<top-level>', {
            'RegExp': 1,
            'computed': 3,
            'currencySymbol': 1,
            'normalizePaymentCurrency': 1,
            'paymentCurrencyFractionDigits': 1,
        }),
        ('handleInput', {
            'amountPattern.value.test': 1,
        }),
    ),
    'frontend/src/components/payment/SubscriptionPlanCard.vue': _approved_call_deltas(
        ('<template:@click>', {
            'handleSelect': 1,
        }),
        ('<top-level>', {
            'computed': 2,
            'isPlanPurchasable': 1,
            'isPlanSoldOut': 1,
            't': 2,
        }),
        ('handleSelect', {
            'emit': 1,
        }),
    ),
    'frontend/src/components/payment/paymentFlow.ts': _approved_call_deltas(
        ('buildCreateOrderPayload', {
            'input.paymentNetwork.trim': 1,
            'input.providerKey.trim': 1,
            'toLowerCase': 2,
            'trim': 2,
        }),
        ('decidePaymentLaunch', {
            'toLowerCase': 2,
            'trim': 2,
        }),
    ),
    'frontend/src/components/user/monitor/MonitorCard.vue': _approved_call_deltas(
        ('<top-level>', {
            'statusLabel': 1,
        }),
    ),
    'frontend/src/features/channel-monitor-v2/RelayPulseMatrix.vue': _approved_call_deltas(
        ('<top-level>', {
            'computed': 1,
            'matrixWheelZoomHint': 1,
        }),
        ('onMatrixWheel', {
            'resolveMatrixWheelZoomTrack': 1,
        }),
    ),
    'frontend/src/views/admin/GroupsView.vue': _approved_call_deltas(
        ('<template:@click>', {
            'createForm.allow_messages_dispatch = !createForm.allow_messages_dispatch': 1,
            'createForm.claude_code_only = !createForm.claude_code_only': 1,
            'createForm.force_openai_fast = !createForm.force_openai_fast': 1,
            'createForm.free_openai_fast = !createForm.free_openai_fast': 1,
            'createForm.is_exclusive = !createForm.is_exclusive': 1,
            'createForm.mcp_xml_inject = !createForm.mcp_xml_inject': 1,
            'createForm.model_routing_enabled = !createForm.model_routing_enabled': 1,
            'createForm.require_oauth_only = !createForm.require_oauth_only': 1,
            'createForm.require_privacy_set = !createForm.require_privacy_set': 1,
            'createModelsListState.enabled = !createModelsListState.enabled': 1,
            'editForm.allow_messages_dispatch = !editForm.allow_messages_dispatch': 1,
            'editForm.claude_code_only = !editForm.claude_code_only': 1,
            'editForm.force_openai_fast = !editForm.force_openai_fast': 1,
            'editForm.free_openai_fast = !editForm.free_openai_fast': 1,
            'editForm.is_exclusive = !editForm.is_exclusive': 1,
            'editForm.mcp_xml_inject = !editForm.mcp_xml_inject': 1,
            'editForm.model_routing_enabled = !editForm.model_routing_enabled': 1,
            'editForm.require_oauth_only = !editForm.require_oauth_only': 1,
            'editForm.require_privacy_set = !editForm.require_privacy_set': 1,
            'editModelsListState.enabled = !editModelsListState.enabled': 1,
        }),
        ('<template:@update:model-value>', {
            'editCodexManifestConfig = $event': 1,
        }),
        ('<top-level>', {
            'blockAllModelsListItems': 2,
            'createInitialModelsListState': 3,
            'createModelsListState.items.filter': 1,
            'editModelsListState.items.filter': 1,
            'invertModelsBlocklistSelection': 2,
            'invertModelsListSelection': 2,
            'loadCandidates': 1,
            'loadModelsListCandidates': 3,
            'minimumBalanceFormValue': 2,
            'modelsListCandidatesTracker.isCurrent': 3,
            'modelsListCandidatesTracker.next': 1,
            'modelsListEndpoint': 4,
            'moveCreateModelsListItem': 2,
            'moveEditModelsListItem': 2,
            'resetModelsListState': 2,
            'selectAllModelsListItems': 2,
            'setModelsListCandidates': 2,
            'toggleModelsBlocklistItem': 2,
        }),
        ('authStore', {
            'useAuthStore': 1,
        }),
        ('buildModelAllowlistConfig', {
            'buildModelsListConfig': 1,
        }),
        ('closeCreateModal', {
            'minimumBalanceFormValue': 1,
            'resetModelsListState': 1,
        }),
        ('closeEditModal', {
            'minimumBalanceFormValue': 1,
            'resetModelsListState': 1,
        }),
        ('handleCreateGroup', {
            'normalizeMinimumBalanceFormValue': 1,
        }),
        ('handleEdit', {
            'adminAPI.accounts.getById': 1,
            'loadModelsListCandidates': 1,
            'minimumBalanceFormValue': 1,
            'resetModelsListState': 1,
        }),
        ('handleUpdateGroup', {
            'normalizeMinimumBalanceFormValue': 1,
        }),
        ('moveCreateModelsListItem', {
            'moveModelsListItem': 1,
        }),
        ('moveEditModelsListItem', {
            'moveModelsListItem': 1,
        }),
        ('openCreateModal', {
            'loadModelsListCandidates': 1,
        }),
    ),
    'frontend/src/views/admin/SettingsView.vue': _approved_call_deltas(
        ('<top-level>', {
            'Number': 1,
        }),
        ('saveSettings', {
            'appStore.showError': 1,
            'localText': 1,
            'paymentChannelSettingsRef.value.validate': 1,
        }),
    ),
    'frontend/src/views/admin/SubscriptionsView.vue': _approved_call_deltas(
        ('<template:@cancel>', {
            'cancelResetQuota': 1,
        }),
        ('<template:@click>', {
            'showBulkResetDialog = true': 1,
        }),
        ('<template:@close>', {
            'showBulkResetDialog = false': 1,
        }),
        ('<template:@completed>', {
            'loadSubscriptions': 1,
        }),
        ('<template:@updated>', {
            'loadSubscriptions': 1,
        }),
        ('<top-level>', {
            'ref': 1,
            't': 1,
        }),
        ('handleResetQuota', {
            'Date.now': 1,
            'Math.random': 1,
            'randomUUID': 1,
        }),
    ),
    'frontend/src/views/admin/affiliates/AdminAffiliateRecordsTable.vue': _approved_call_deltas(
        ('<template:@change>', {
            'reloadFromFirstPage': 1,
        }),
        ('<template:@clear>', {
            'clearSelection': 1,
        }),
        ('<template:@click>', {
            'refreshRecords': 1,
        }),
        ('<template:@completed>', {
            'handleReversalCompleted': 1,
        }),
        ('<template:@update:selected-keys>', {
            'handleSelectionChange': 1,
        }),
        ('<top-level>', {
            'formatAmount': 3,
            'formatDateTime': 1,
            't': 9,
        }),
        ('handlePageChange', {
            'clearSelection': 1,
        }),
        ('handlePageSizeChange', {
            'clearSelection': 1,
        }),
        ('handleReversalCompleted', {
            'appStore.showSuccess': 1,
            'clearSelection': 1,
            'formatAmount': 1,
            'loadRecords': 1,
            't': 1,
        }),
        ('handleSelectionChange', {
            'Number': 1,
            'Number.isInteger': 1,
            'filter': 1,
            'map': 1,
            'slice': 1,
        }),
        ('handleSort', {
            'clearSelection': 1,
        }),
        ('rebateSelectionLabel', {
            't': 1,
        }),
        ('refreshRecords', {
            'clearSelection': 1,
            'loadRecords': 1,
        }),
        ('reloadFromFirstPage', {
            'clearSelection': 1,
        }),
        ('selectedRebateRecords', {
            'Set': 1,
            'computed': 1,
            'filter': 1,
            'selected.has': 1,
        }),
    ),
    'frontend/src/views/admin/groupModelAllowlist.ts': _approved_call_deltas(
        ('<top-level>', {
            'blockedModels.has': 1,
            'blockedModelsForCandidates': 1,
            'buildBlockedModelsPayload': 1,
            'createModelsListState': 1,
            'includeSavedBlockedModels': 1,
            'map': 1,
            'normalizeBlockedModels': 1,
            'normalizeModels': 1,
            'setModelsListCandidates': 1,
            'state.items.filter': 1,
        }),
        ('invertModelsListSelection', {
            'state.items.forEach': 1,
        }),
        ('moveModelAllowlistItem', {
            'state.items.splice': 2,
        }),
        ('selectAllModelsListItems', {
            'state.items.forEach': 1,
        }),
        ('setModelAllowlistCandidates', {
            'Set': 2,
            'currentSelected.has': 1,
            'map': 1,
            'normalizeModels': 2,
            'normalizedCandidates.includes': 1,
            'savedSelected.has': 1,
            'selectionOrder.map': 1,
            'state.items.filter': 1,
            'state.items.map': 1,
        }),
        ('toggleModelAllowlistItem', {
            'state.items.find': 1,
        }),
        ('toggleModelsListItem', {
            'state.items.find': 1,
        }),
    ),
    'frontend/src/views/admin/orders/AdminPaymentPlansView.vue': _approved_call_deltas(
        ('<top-level>', {
            'canListSoldOutPlan': 3,
            'isPlanSoldOut': 3,
            't': 4,
        }),
        ('toggleForSale', {
            'appStore.showError': 1,
            'canListSoldOutPlan': 1,
            'isPlanSoldOut': 1,
            't': 1,
        }),
    ),
    'frontend/src/views/admin/orders/PlanEditDialog.vue': _approved_call_deltas(
        ('<template:@click>', {
            'togglePlanForSale': 1,
        }),
        ('<template:@update:enabled>', {
            'handleRenewalEnabled': 1,
        }),
        ('<template:@update:grace-days>', {
            'planForm.renewal_grace_days = $event': 1,
        }),
        ('<template:@update:model-value>', {
            'handleRemainingQuantityInput': 1,
        }),
        ('<top-level>', {
            'String': 1,
            'computed': 1,
            'ref': 5,
            'remainingQuantityInput.value.trim': 1,
        }),
        ('buildPlanPayload', {
            'inventoryQuantityValue': 2,
        }),
        ('handleSavePlan', {
            'appStore.showError': 2,
        }),
        ('remainingQuantityError', {
            'computed': 1,
            'isInventoryQuantity': 1,
            'remainingQuantityInput.value.trim': 1,
            't': 1,
        }),
        ('renewalGraceDaysError', {
            'Number.isInteger': 1,
            'computed': 1,
            't': 1,
        }),
        ('togglePlanForSale', {
            'appStore.showError': 1,
            'remainingQuantityInput.value.trim': 1,
            't': 1,
        }),
    ),
    'frontend/src/views/user/KeysView.vue': _approved_call_deltas(
        ('<template:@busy-change>', {
            'bulkActionBusy = $event': 1,
        }),
        ('<template:@click>', {
            'refreshApiKeys': 1,
        }),
        ('<template:@completed>', {
            'handleBulkCompleted': 1,
        }),
        ('<template:@update:selected-ids>', {
            'selectedKeyIds = $event': 1,
        }),
        ('<template:@update:selected-keys>', {
            'handleTableSelectionChange': 1,
        }),
        ('<top-level>', {
            'balanceRequirementForGroup': 2,
            'balanceRequirementsByGroupID.value.get': 1,
            'computed': 1,
            'customApiKeyBulkText': 1,
            'groupBalanceRequirement': 1,
            'groupBalanceRequirementsByID': 1,
            'ref': 1,
        }),
        ('changeGroup', {
            'balanceRequirementForGroup': 1,
            'minimumBalanceErrorToast': 1,
        }),
        ('handleBulkCompleted', {
            'loadApiKeys': 1,
        }),
        ('handleSubmit', {
            'minimumBalanceErrorToast': 1,
        }),
        ('handleTableSelectionChange', {
            'Set': 1,
            'apiKeys.value.map': 1,
            'keys.filter': 1,
            'handleSelectionChange': 1,
            'visibleKeyIds.has': 1,
        }),
        ('loadApiKeys', {
            'Set': 1,
            'response.items.map': 1,
            'selectedKeyIds.value.filter': 1,
            'visibleKeyIds.has': 1,
        }),
        ('refreshApiKeys', {
            'loadApiKeys': 1,
        }),
    ),
    'frontend/src/views/user/PaymentView.vue': _approved_call_deltas(
        ('<template:@cancel>', {
            'cancelBepusdtNetworkSelection': 1,
        }),
        ('<template:@confirm>', {
            'confirmBepusdtNetworkSelection': 1,
        }),
        ('<template:@select>', {
            'selectedChannelId = $event': 2,
        }),
        ('<top-level>', {
            'appStore.showWarning': 2,
            'appendBackupChannelHint': 1,
            'checkout.value.plans.find': 1,
            'createOrder': 1,
            'extractI18nErrorMessage': 1,
            'findPaymentChannel': 3,
            'groupPlans.filter': 1,
            'isPlanPurchasable': 2,
            'paymentAPI.getCheckoutInfo': 1,
            'paymentChannelSupports': 2,
            'paymentStore.createOrder': 1,
            'planAvailabilityError': 1,
            'ref': 1,
            'router.replace': 1,
            'router.resolve': 1,
            'synchronizePlanAvailability': 1,
            't': 2,
            'usePaymentChannelPricing': 1,
            'usePaymentChannelRecovery': 1,
        }),
        ('applyScenarioError', {
            'appendBackupChannelHint': 1,
        }),
        ('beginOrder', {
            'createOrder': 1,
            'isBepusdtNativeChannel': 1,
        }),
        ('confirmBepusdtNetworkSelection', {
            'createOrder': 1,
        }),
        ('confirmSubscribe', {
            'appStore.showWarning': 1,
            'beginOrder': 1,
            'isPlanPurchasable': 1,
            't': 1,
        }),
        ('handleSubmitRecharge', {
            'beginOrder': 1,
        }),
        ('isBepusdtNativeChannel', {
            'Array.isArray': 1,
        }),
        ('selectPlan', {
            'appStore.showWarning': 1,
            'isPlanPurchasable': 1,
            't': 1,
        }),
        ('selectPlanFromModal', {
            'appStore.showWarning': 1,
            'isPlanPurchasable': 1,
            't': 1,
        }),
    ),
}
for _path, _calls in _v025_baseline_call_approvals.items():
    BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v025_vendor_commit, _path)] = _calls
_v025_baseline_control_approvals: dict[str, tuple[tuple[str, str], ...]] = {
    'backend/internal/handler/admin/setting_handler.go': (
        ('GetSettings', 'if err != nil {'),
    ),
    'backend/internal/handler/admin/setting_handler_update.go': (
        ('UpdateSettings', 'if err != nil {'),
    ),
    'backend/internal/handler/admin/subscription_handler.go': (
        ('ResetQuota', 'if resetter == nil {'),
        ('ResetQuota', 'if err != nil {'),
        ('ResetQuota', 'if idempotencyKey == "" {'),
        ('ResetQuota', 'if err != nil {'),
        ('ResetQuota', 'if err != nil {'),
        ('ResetQuota', 'if !ok {'),
        ('ResetQuota', 'if execErr != nil {'),
    ),
    'backend/internal/handler/admin/system_handler.go': (
        ('Rollback', 'if err := c.ShouldBindJSON(&req); err != nil {'),
        ('Rollback', 'if targetVersion == "" {'),
        ('PerformUpdate', 'if errors.Is(err, customupdater.ErrNoUpdateAvailable) {'),
    ),
    'backend/internal/handler/api_key_handler.go': (
        ('GetAvailableGroups', 'for i := range options {'),
        ('GetAvailableGroups', 'if requirement := options[i].BalanceRequirement; requirement != nil {'),
    ),
    'backend/internal/handler/auth_wechat_oauth.go': (
        ('WeChatPaymentOAuthCallback', 'if paymentContext.ProviderKey != "" && paymentContext.ProviderKey != payment.TypeWxpay {'),
        ('WeChatPaymentOAuthStart', 'if contextToken := strings.TrimSpace(c.Query("payment_context_token")); contextToken != "" {'),
        ('WeChatPaymentOAuthStart', 'if parseErr != nil {'),
        ('WeChatPaymentOAuthStart', 'if paymentContext.PaymentType == "" {'),
        ('WeChatPaymentOAuthStart', 'if paymentContext.ProviderKey != "" && paymentContext.ProviderKey != payment.TypeWxpay {'),
    ),
    'backend/internal/handler/batch_image_handler.go': (
        ('batchImageError', 'if service.IsGroupModelBlockedError(err) {'),
    ),
    'backend/internal/handler/channel_monitor_user_handler.go': (
        ('List', 'if h.groupRateResolver != nil {'),
        ('List', 'if rate, ok := groupRates[v.ID]; ok {'),
    ),
    'backend/internal/handler/gateway_handler.go': (
        ('billingErrorDetails', 'if pkgerrors.Reason(err) == groupaccess.MinimumBalanceNotMetReason {'),
        ('Models', 'if h.gatewayService != nil {'),
    ),
    'backend/internal/handler/gateway_handler_chat_completions.go': (
        ('ChatCompletions', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
        ('chatCompletionsErrorResponse', 'if status == http.StatusNotFound && errType == "model_not_found" {'),
    ),
    'backend/internal/handler/gateway_handler_responses.go': (
        ('Responses', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
    ),
    'backend/internal/handler/gateway_web_search.go': (
        ('extractGrokWebSearchSources', 'if item.Get("type").String() == "web_search_call" {'),
        ('WebSearch', 'if service.IsGroupModelBlockedError(err) {'),
        ('doGrokNativeWebSearch', 'if upstreamModel == "" {'),
        ('doGrokNativeWebSearch', 'if !enforceGroupModelAccess(c, upstreamModel) {'),
        ('WebSearch', 'if decision := h.checkSecurityAudit(c, reqLog, apiKey, subject, service.ContentModerationProtocolOpenAIChat, xai.DefaultTextModel, auditBody); decision != nil && !decision.AllowNextStage {'),
    ),
    'backend/internal/handler/gemini_v1beta_handler.go': (
        ('GeminiV1BetaListModels', 'if err != nil {'),
        ('GeminiV1BetaListModels', 'if apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() {'),
        ('GeminiV1BetaListModels', 'if filtered, _, ok := filterUpstreamGeminiModelsBody(body, apiKey.Group.ModelAllowlist); ok {'),
        ('GeminiV1BetaListModels', 'if apiKey.Group != nil {'),
        ('GeminiV1BetaListModels', 'if apiKey.Group.ModelAllowlistEnabled() {'),
        ('GeminiV1BetaListModels', 'if err != nil {'),
        ('GeminiV1BetaListModels', 'if models, ok := customGeminiModelsList(apiKey.Group); ok {'),
        ('GeminiV1BetaListModels', 'if apiKey.Group != nil {'),
        ('GeminiV1BetaListModels', 'if filterErr != nil {'),
        ('GeminiV1BetaListModels', 'if changed {'),
        ('GeminiV1BetaGetModel', 'if !enforceGroupModelAccess(c, modelName) {'),
        ('GeminiV1BetaModels', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
    ),
    'backend/internal/handler/image_task_handler.go': (
        ('run', 'if !h.refreshGroupModelAccessBeforeRun(taskID, taskCtx) {'),
    ),
    'backend/internal/handler/no_account_error.go': (
        ('classifyNoAccountErrorFromGin', 'if c != nil {'),
        ('classifyNoAccountErrorFromGin', 'if classification.LocalPolicyDenied {'),
        ('classifyNoAccountErrorFromGin', '} else if classification.ModelNotFound {'),
    ),
    'backend/internal/handler/openai_alpha_search.go': (
        ('AlphaSearch', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
    ),
    'backend/internal/handler/openai_chat_completions.go': (
        ('ChatCompletions', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
    ),
    'backend/internal/handler/openai_codex_models_handler.go': (
        ('CodexModels', 'if err := h.gatewayService.MergeGroupConfiguredCodexModels(c.Request.Context(), apiKey.Group, manifest, manifestIfNoneMatch); err != nil {'),
        ('CodexModels', 'if !manifest.NotModified {'),
        ('CodexModels', 'if len(apiKey.Group.ModelsListConfig.BlockedModels) > 0 {'),
        ('CodexModels', 'if err != nil {'),
        ('CodexModels', 'if c.Request.Context().Err() != nil {'),
        ('CodexModels', 'if configured {'),
        ('CodexModels', 'if filterErr != nil {'),
        ('CodexModels', 'if changed {'),
        ('CodexModels', 'if filterErr != nil {'),
        ('CodexModels', 'if changed {'),
    ),
    'backend/internal/handler/openai_embeddings.go': (
        ('Embeddings', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
    ),
    'backend/internal/handler/openai_gateway_count_tokens.go': (
        ('CountTokens', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
    ),
    'backend/internal/handler/openai_gateway_handler.go': (
        ('ensureForwardErrorResponse', 'if c.Request != nil && c.Request.Context().Err() != nil {'),
        ('Responses', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
        ('Responses', 'if channelMapping.Mapped {'),
        ('ResponsesWebSocket', 'if cls.ModelNotFound {'),
        ('ResponsesWebSocket', '} else if lastFailoverErr != nil {'),
        ('ResponsesWebSocket', 'if cls.ModelNotFound {'),
        ('ResponsesWebSocket', '} else if lastFailoverErr != nil {'),
        ('errorResponse', 'if status == http.StatusNotFound && errType == "model_not_found" {'),
        ('Messages', 'if !bindGroupModelAccessChannelMapping(c, channelMappingMsg) {'),
        ('ResponsesWebSocket', 'if apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() && !apiKey.Group.ModelAllowlist.Allows(model) {'),
        ('ResponsesWebSocket', 'if accessErr := service.CheckGroupModelAccess(ctx, model); accessErr != nil {'),
        ('ResponsesWebSocket', 'if mapping.Mapped {'),
        ('ResponsesWebSocket', 'if accessErr := service.CheckGroupModelAccess(turnAccessCtx, mapping.MappedModel); accessErr != nil {'),
        ('ResponsesWebSocket', 'if accessErr := service.CheckOpenAIAccountModelAccess(turnAccessCtx, account, mapping.MappedModel, false); accessErr != nil {'),
        ('handleFailoverExhausted', 'if statusCode == http.StatusBadRequest &&'),
        ('ResponsesWebSocket', 'if apiKey.Group != nil && apiKey.Group.ModelAllowlistEnabled() && !apiKey.Group.ModelAllowlist.Allows(reqModel) {'),
        ('ResponsesWebSocket', 'if accessErr := service.CheckGroupModelAccess(ctx, reqModel); accessErr != nil {'),
        ('ResponsesWebSocket', 'if service.GetOpsCyberPolicy(c) != nil {'),
        ('ResponsesWebSocket', 'if channelMappingWS.Mapped {'),
        ('ResponsesWebSocket', 'if accessErr := service.CheckGroupModelAccess(ctx, channelMappingWS.MappedModel); accessErr != nil {'),
        ('ResponsesWebSocket', 'if channelMappingWS.Mapped && strings.TrimSpace(channelMappingWS.MappedModel) != "" {'),
        ('rejectIfCyberSessionBlocked', 'if h.contentModerationService == nil ||'),
    ),
    'backend/internal/handler/openai_images.go': (
        ('Images', 'if !bindGroupModelAccessChannelMapping(c, channelMapping) {'),
    ),
    'backend/internal/handler/openai_live.go': (
        ('Live', 'if cls.ModelNotFound {'),
        ('Live', 'if service.IsGroupModelBlockedError(err) {'),
        ('Live', 'if model == "" {'),
        ('Live', 'if errors.Is(err, service.ErrNoAvailableAccounts) {'),
    ),
    'backend/internal/handler/payment_handler.go': (
        ('GetCheckoutInfo', 'if err != nil {'),
        ('applyWeChatPaymentResumeClaims', 'if providerKey != "" {'),
        ('applyWeChatPaymentResumeClaims', 'if req.ProviderKey != "" && !strings.EqualFold(strings.TrimSpace(req.ProviderKey), providerKey) {'),
        ('applyWeChatPaymentResumeClaims', 'if !paymentchannels.IsValidSelection(paymentType, providerKey) {'),
        ('applyWeChatPaymentResumeClaims', 'if claims.FeeRate != nil {'),
        ('applyWeChatPaymentResumeClaims', 'if math.IsNaN(*claims.FeeRate) || math.IsInf(*claims.FeeRate, 0) || *claims.FeeRate < 0 || *claims.FeeRate > 100 {'),
        ('GetCheckoutInfo', 'if err != nil {'),
    ),
    'backend/internal/handler/payment_webhook_handler.go': (
        ('handleNotify', 'if notification != nil && notification.Metadata["protocol"] == paymentchannels.EasyPayProtocolBepusdt {'),
        ('extractOutTradeNo', 'if outTradeNo := values.Get("out_trade_no"); outTradeNo != "" {'),
        ('extractOutTradeNo', 'if err := json.Unmarshal([]byte(rawBody), &payload); err == nil {'),
        ('handleNotify', 'if providerKey == payment.TypeEasyPay && strings.HasPrefix(strings.TrimSpace(rawBody), "{") {'),
    ),
    'backend/internal/payment/load_balancer.go': (
        ('SelectInstance', 'if err != nil {'),
        ('SelectInstance', 'if result.UsageLoadError != nil {'),
        ('SelectInstance', 'for _, rejection := range result.LimitRejections {'),
    ),
    'backend/internal/payment/provider/easypay.go': (
        ('NewEasyPay', 'if err != nil {'),
        ('NewEasyPay', 'if strings.TrimSpace(config["apiBase"]) == "" {'),
        ('NewEasyPay', 'if protocol == paymentchannels.EasyPayProtocolBepusdt {'),
        ('NewEasyPay', 'if strings.TrimSpace(config[paymentchannels.EasyPayAPITokenConfigKey]) == "" {'),
        ('NewEasyPay', 'for _, k := range []string{"notifyUrl", "returnUrl"} {'),
        ('NewEasyPay', 'if strings.TrimSpace(config[k]) == "" {'),
        ('NewEasyPay', 'if _, err := paymentchannels.ParseBepusdtNetworks(config[paymentchannels.BepusdtNetworksConfigKey]); err != nil {'),
        ('NewEasyPay', 'for _, k := range []string{"pid", "pkey", "notifyUrl", "returnUrl"} {'),
        ('NewEasyPay', 'if strings.TrimSpace(config[k]) == "" {'),
        ('SupportedTypes', 'if paymentchannels.IsBepusdtNativeConfig(e.config) {'),
        ('CreatePayment', 'if paymentchannels.IsBepusdtNativeConfig(e.config) {'),
        ('QueryOrder', 'if paymentchannels.IsBepusdtNativeConfig(e.config) {'),
        ('QueryOrder', 'if err != nil {'),
        ('QueryOrder', 'if err != nil {'),
        ('QueryOrder', 'switch response.Status {'),
        ('VerifyNotification', 'if paymentchannels.IsBepusdtNativeConfig(e.config) {'),
        ('VerifyNotification', 'if err != nil {'),
        ('VerifyNotification', 'if notification.Status == 2 {'),
        ('Refund', 'if paymentchannels.IsBepusdtNativeConfig(e.config) {'),
    ),
    'backend/internal/server/middleware/api_key_auth.go': (
        ('apiKeyAuthWithSubscription', 'if !bindAndEnforceGroupModelAccess(c, apiKey) {'),
        ('apiKeyAuthWithSubscription', 'if !bindAndEnforceGroupModelAccess(c, apiKey) {'),
    ),
    'backend/internal/server/middleware/api_key_auth_google.go': (
        ('APIKeyAuthWithSubscriptionGoogle', 'if !bindAndEnforceGroupModelAccess(c, apiKey) {'),
        ('APIKeyAuthWithSubscriptionGoogle', 'if !bindAndEnforceGroupModelAccess(c, apiKey) {'),
    ),
    'backend/internal/server/routes/gateway.go': (
        ('compositeGeminiTargetPlatformMiddleware', 'if compositeMappedModelBlocked(c, decision.UpstreamModel) {'),
        ('compositeTargetPlatformMiddleware', 'if compositeMappedModelBlocked(c, decision.UpstreamModel) {'),
    ),
    'backend/internal/service/admin_group.go': (
        ('UpdateGroup', 'if normalizeErr != nil {'),
        ('UpdateGroup', 'if input.ModelsListConfig != nil {'),
        ('GetGroupModelsListCandidates', 'if model == "" {'),
        ('GetGroupModelsListCandidates', 'if _, ok := seen[model]; ok {'),
        ('GetGroupModelsListCandidates', 'for requestedModel, upstreamModel := range acc.GetModelMapping() {'),
        ('GetGroupModelsListCandidates', 'if selectedGroup != nil {'),
        ('GetGroupModelsListCandidates', 'for requestedModel, upstreamModel := range cfg.ExactModelMappings {'),
        ('GetGroupModelsListCandidates', 'if id > 0 && platform == PlatformComposite && s.compositeRouteRepo != nil {'),
        ('GetGroupModelsListCandidates', 'if err != nil {'),
        ('GetGroupModelsListCandidates', 'for _, route := range routes {'),
        ('GetGroupModelsListCandidates', 'if id > 0 && s.channelRepo != nil {'),
        ('GetGroupModelsListCandidates', 'if err != nil {'),
        ('GetGroupModelsListCandidates', 'for _, channel := range channels {'),
        ('GetGroupModelsListCandidates', 'if !containsInt64(channel.GroupIDs, id) {'),
        ('GetGroupModelsListCandidates', 'for mappingPlatform, mapping := range channel.ModelMapping {'),
        ('GetGroupModelsListCandidates', 'if platform != PlatformComposite && mappingPlatform != platform {'),
        ('GetGroupModelsListCandidates', 'for requestedModel, upstreamModel := range mapping {'),
        ('ListCompositeRoutes', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {'),
        ('CreateCompositeRoute', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {'),
        ('UpdateCompositeRoute', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {'),
        ('DeleteGroupIfEmpty', 'if s.emptyGroupDeleteRepo == nil {'),
        ('DeleteGroupIfEmpty', 'if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple && s.groupRepo != nil {'),
        ('DeleteGroupIfEmpty', 'if err != nil {'),
        ('DeleteGroupIfEmpty', 'if err := s.validateSimpleModeGroupAccess(group); err != nil {'),
        ('DeleteCompositeRoute', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {'),
        ('GetGroupRateMultipliers', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationMultiplier); err != nil {'),
        ('PreviewCompositeRoute', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationCompositeRoute); err != nil {'),
        ('ClearGroupRateMultipliers', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationMultiplier); err != nil {'),
        ('BatchSetGroupRateMultipliers', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationMultiplier); err != nil {'),
        ('UpdateGroup', 'if NormalizeGroupPlatform(input.Platform) == PlatformComposite {'),
        ('ClearGroupRPMOverrides', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationRPMOverride); err != nil {'),
        ('UpdateGroup', 'if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple && group.Platform == PlatformComposite {'),
        ('BatchSetGroupRPMOverrides', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationRPMOverride); err != nil {'),
        ('UpdateGroup', 'if input.MinimumBalance != nil {'),
        ('UpdateGroup', 'if math.IsNaN(*input.MinimumBalance) || math.IsInf(*input.MinimumBalance, 0) || *input.MinimumBalance < 0 {'),
        ('UpdateGroupSortOrders', 'if err := ValidateSimpleModeGroupOperation(s.cfg, AdminGroupOperationSort); err != nil {'),
        ('AdminUpdateAPIKeyGroupID', 'if (*groupID == 0 && apiKey.GroupID == nil) ||'),
        ('AdminUpdateAPIKeyGroupID', 'if err := s.apiKeyRepo.Update(ctx, apiKey, APIKeyUpdateFields{GroupID: true}); err != nil {'),
        ('AdminUpdateAPIKeyGroupID', 'if s.authCacheInvalidator != nil {'),
        ('AdminUpdateAPIKeyGroupID', 'if err := s.checkGroupMinimumBalanceForUser(ctx, apiKey.UserID, group); err != nil {'),
        ('CreateGroup', 'if platform == PlatformComposite {'),
        ('CreateGroup', 'if math.IsNaN(input.MinimumBalance) || math.IsInf(input.MinimumBalance, 0) || input.MinimumBalance < 0 {'),
        ('CreateGroup', 'if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple && platform == PlatformComposite {'),
        ('CreateGroup', 'if err != nil {'),
        ('ReplaceUserGroup', 'if migrated > 0 {'),
        ('ReplaceUserGroup', 'if err := s.checkGroupMinimumBalanceForUser(opCtx, userID, newGroup); err != nil {'),
        ('ReplaceUserGroup', 'if err := s.userRepo.AddGroupToAllowedGroups(opCtx, userID, newGroupID); err != nil {'),
    ),
    'backend/internal/service/antigravity_gateway_claude.go': (
        ('Forward', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
    ),
    'backend/internal/service/antigravity_gateway_compat.go': (
        ('prepareAntigravityCompatCall', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
    ),
    'backend/internal/service/antigravity_gateway_gemini.go': (
        ('ForwardGemini', 'if mappedModel != "" {'),
        ('ForwardGemini', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
        ('ForwardGemini', 'if accessErr := enforceResolvedModelAccess(ctx, c, fallbackModel); accessErr != nil {'),
    ),
    'backend/internal/service/antigravity_gateway_upstream.go': (
        ('ForwardUpstream', 'if err := enforceResolvedModelAccess(ctx, c, originalModel); err != nil {'),
    ),
    'backend/internal/service/api_key_service.go': (
        ('Update', 'if groupChanged {'),
        ('Update', 'if err != nil {'),
        ('Update', 'if err != nil {'),
        ('Update', 'if !s.canUserBindGroup(ctx, user, group) {'),
        ('Update', 'if err := groupaccess.CheckMinimumBalance(group.ID, group.Name, user.Balance, group.MinimumBalance); err != nil {'),
        ('Create', 'if err := groupaccess.CheckMinimumBalance(group.ID, group.Name, user.Balance, group.MinimumBalance); err != nil {'),
    ),
    'backend/internal/service/batch_image_public.go': (
        ('Submit', 'if releaseErr := s.releaseFailedSubmitHold(ctx, job, requestHash); releaseErr != nil {'),
        ('Submit', 'if policyErr != nil {'),
        ('ListModels', 'if err != nil {'),
        ('ListModels', 'if modelAccessBlocksGatewayAccount(ctx, &account, model) {'),
        ('Submit', 'if err != nil {'),
        ('Submit', 'if err := CheckGroupModelAccess(ctx, normalized.Model); err != nil {'),
        ('selectProviderAndAccount', 'if blockedErr != nil {'),
        ('selectProviderAndAccount', 'if accessErr := CheckGatewayAccountModelAccess(ctx, &account, model); accessErr != nil {'),
        ('Submit', 'if policyErr == nil {'),
        ('Submit', 'if group != nil && group.MinimumBalance > 0 {'),
        ('Submit', 'if s.UserRepo == nil {'),
        ('Submit', 'if err != nil {'),
        ('Submit', 'if err := groupaccess.CheckMinimumBalance(group.ID, group.Name, user.Balance, group.MinimumBalance); err != nil {'),
        ('Submit', 'if policyErr == nil {'),
    ),
    'backend/internal/service/billing_cache_service.go': (
        ('CheckBillingEligibility', 'if err != nil {'),
        ('CheckBillingEligibility', 'if !groupMinimumBalanceEnabled && s.circuitBreaker != nil && !s.circuitBreaker.Allow() {'),
    ),
    'backend/internal/service/channel_monitor_service.go': (
        ('validateCreateParams', 'if err := validateGroupRateOverride(p.GroupRateOverride); err != nil {'),
        ('validateCreateParams', 'if err := validateGroupRateDisplayTemplate(p.GroupRateDisplayTemplate); err != nil {'),
        ('applyMonitorUpdate', 'if p.ClearGroupRateOverride {'),
        ('applyMonitorUpdate', '} else if p.GroupRateOverride != nil {'),
        ('applyMonitorUpdate', 'if err := validateGroupRateOverride(p.GroupRateOverride); err != nil {'),
        ('applyMonitorUpdate', 'if p.GroupRateDisplayTemplate != nil {'),
        ('applyMonitorUpdate', 'if err := validateGroupRateDisplayTemplate(*p.GroupRateDisplayTemplate); err != nil {'),
    ),
    'backend/internal/service/content_moderation.go': (
        ('RecordCyberPolicyEvent', 'if s.tryRecordCustomCyberPolicyEvent(ctx, in) {'),
        ('parseContentModerationConfig', 'if err := json.Unmarshal([]byte(raw), &fields); err == nil {'),
        ('parseContentModerationConfig', 'if _, ok := fields["api_audit_ban_threshold"]; !ok {'),
        ('RecordCyberPolicyEvent', 'if err := s.sendCyberPolicyEmail(ctx, cfg, log); err != nil {'),
        ('UpdateConfig', 'if input.APIAuditBanEnabled != nil {'),
        ('UpdateConfig', 'if input.APIAuditBanThreshold != nil {'),
        ('UpdateConfig', 'if err := validateContentModerationAPIAuditBanThreshold(*input.APIAuditBanThreshold); err != nil {'),
        ('UpdateConfig', 'if input.UserBanThresholds != nil {'),
        ('validateConfig', 'if err := validateContentModerationUserBanThresholdOverrides(cfg.UserBanThresholds); err != nil {'),
        ('validateConfig', 'if err := validateContentModerationAPIAuditBanThreshold(cfg.APIAuditBanThreshold); err != nil {'),
        ('UpdateConfig', 'if input.APIAuditScope != nil {'),
        ('validateConfig', 'if err := validateContentModerationAPIAuditScope(cfg, requireAPIAuditScope); err != nil {'),
        ('validateConfig', 'if !cfg.APIAuditScope.AllInScope && s.groupRepo != nil {'),
        ('validateConfig', 'for _, groupID := range cfg.APIAuditScope.GroupIDs {'),
        ('validateConfig', 'if _, err := s.groupRepo.GetByIDLite(ctx, groupID); err != nil {'),
        ('normalize', 'if validateContentModerationAPIAuditBanThreshold(cfg.APIAuditBanThreshold) != nil {'),
        ('UpdateConfig', 'if err := s.reconcileDeletedContentModerationGroups(ctx, persistedCfg, cfg); err != nil {'),
        ('worker', 'if latestSnapshot, latestErr := s.loadRuntimeSnapshot(ctx); latestErr == nil && latestSnapshot != nil && latestSnapshot.config != nil {'),
        ('worker', 'if !cfg.includesAPIAuditGroup(task.input.GroupID) {'),
        ('applyFlaggedAccountSideEffects', 'if n, err := s.countFlaggedByUserSince(ctx, *log.UserID, since, cfg.CyberPolicyExcludeFromBanCount); err == nil {'),
        ('applyFlaggedAccountSideEffects', 'if cfg.AutoBanEnabled && evaluation.Reached && s.userRepo != nil {'),
        ('Check', 'if !inAPIAuditScope {'),
        ('Check', 'if cfg.Mode == ContentModerationModePreBlock {'),
    ),
    'backend/internal/service/content_moderation_email.go': (
        ('buildCyberPolicyNoticeEmailBody', 'if cfg != nil && cfg.BanThreshold > 0 {'),
    ),
    'backend/internal/service/gateway_bedrock.go': (
        ('forwardBedrock', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
    ),
    'backend/internal/service/gateway_count_tokens.go': (
        ('ForwardCountTokens', 'if model := resolveGatewayAccountModelForAccess(ctx, account, parsed.Model); model != "" {'),
        ('ForwardCountTokens', 'if err := enforceResolvedModelAccess(ctx, c, model); err != nil {'),
    ),
    'backend/internal/service/gateway_forward.go': (
        ('Forward', 'if model := resolveGatewayAccountModelForAccess(ctx, account, parsed.Model); model != "" {'),
        ('Forward', 'if err := enforceResolvedModelAccess(ctx, c, model); err != nil {'),
    ),
    'backend/internal/service/gateway_forward_as_chat_completions.go': (
        ('ForwardAsChatCompletions', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
    ),
    'backend/internal/service/gateway_forward_as_responses.go': (
        ('ForwardAsResponses', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
    ),
    'backend/internal/service/gateway_model_availability.go': (
        ('DiagnoseModelAvailabilityForPlatform', 'if modelAccessBlocksGatewayAccount(ctx, &accounts[i], requestedModel) &&'),
    ),
    'backend/internal/service/gateway_scheduling.go': (
        ('isModelSupportedByAccountWithContext', 'if modelAccessBlocksGatewayAccount(ctx, account, requestedModel) {'),
    ),
    'backend/internal/service/gemini_chat_completions_compat_service.go': (
        ('forwardClaudeBodyAsChatCompletions', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
    ),
    'backend/internal/service/gemini_messages_compat_service.go': (
        ('ForwardNative', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
        ('Forward', 'if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {'),
    ),
    'backend/internal/service/grok_audio.go': (
        ('ProxyGrokRealtime', 'if err := enforceResolvedModelAccess(ctx, c, model); err != nil {'),
        ('ForwardGrokVoice', 'if requestedModel := strings.TrimSpace(gjson.GetBytes(body, "model").String()); requestedModel != "" {'),
        ('ForwardGrokVoice', 'if upstreamModel == "" {'),
        ('ForwardGrokVoice', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/grok_media.go': (
        ('ForwardGrokMedia', 'if endpoint.RequiresRequestBody() {'),
        ('ForwardGrokMedia', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/idempotency.go': (
        ('Execute', 'if err != nil {'),
    ),
    'backend/internal/service/openai_alpha_search.go': (
        ('ForwardAlphaSearch', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_embeddings.go': (
        ('ForwardEmbeddings', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_gateway_chat_completions.go': (
        ('forwardAsChatCompletions', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_gateway_chat_completions_raw.go': (
        ('forwardAsRawChatCompletions', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_gateway_count_tokens.go': (
        ('ForwardCountTokensAsAnthropic', 'if err := enforceResolvedModelAccess(ctx, c, prepared.UpstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_gateway_forward.go': (
        ('Forward', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_gateway_grok.go': (
        ('forwardGrokResponses', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_gateway_messages.go': (
        ('ForwardAsAnthropic', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_gateway_messages_chat_fallback.go': (
        ('forwardAnthropicViaRawChatCompletions', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_gateway_model_availability.go': (
        ('DiagnoseModelAvailabilityForPlatform', 'if modelAccessBlocksOpenAIAccount(ctx, &accounts[i], requestedModel, false) {'),
    ),
    'backend/internal/service/openai_gateway_scheduling.go': (
        ('openAICompatibleAccountEligibilityFailureReasonBeforeProfit', 'if modelAccessBlocksOpenAIAccount(ctx, account, requestedModel, requireCompact) {'),
    ),
    'backend/internal/service/openai_images.go': (
        ('forwardOpenAIImagesAPIKey', 'if err := enforceResolvedModelAccess(ctx, c, upstreamModel); err != nil {'),
    ),
    'backend/internal/service/openai_images_responses.go': (
        ('forwardOpenAIImagesOAuth', 'if err := enforceResolvedModelAccess(ctx, c, requestModel); err != nil {'),
    ),
    'backend/internal/service/openai_live.go': (
        ('CreateLiveCall', 'if err := CheckGroupModelAccess(ctx, requestedModel); err != nil {'),
        ('createUpstreamLiveCall', 'if err := enforceResolvedModelAccess(ctx, nil, upstreamModel); err != nil {'),
        ('createUpstreamLiveCall', 'if strings.TrimSpace(gjson.GetBytes(request.Session, "model").String()) != "" && upstreamModel != requestedModel {'),
        ('CreateLiveCall', 'if accessErr := CheckOpenAIAccountModelAccess(ctx, account, requestedModel, false); accessErr != nil {'),
        ('CreateLiveCall', 'if selection.ReleaseFunc != nil {'),
    ),
    'backend/internal/service/payment_config_plans.go': (
        ('CreatePlan', 'if err != nil {'),
        ('CreatePlan', 'if err := subscriptioninventory.ValidateConfiguredQuantity(req.RemainingQuantity, soldOutAction); err != nil {'),
        ('CreatePlan', 'if err := subscriptioninventory.ValidateRenewalGraceDays(req.RenewalGraceDays); err != nil {'),
        ('validatePlanPatch', 'if req.RenewalGraceDays != nil {'),
        ('validatePlanPatch', 'if err := subscriptioninventory.ValidateRenewalGraceDays(*req.RenewalGraceDays); err != nil {'),
        ('validatePlanPatch', 'if err := subscriptioninventory.ValidateSoldOutActionPatch(req.SoldOutAction); err != nil {'),
    ),
    'backend/internal/service/payment_config_providers.go': (
        ('UpdateProviderInstance', 'if err := validateEasyPayNativeInstance(configToValidate, nextSupportedTypes, nextPaymentMode, nextRefundEnabled); err != nil {'),
        ('validateEasyPayCustomMethods', 'switch paymentchannels.ClassifyEasyPayCustomType(method.Type) {'),
        ('validateEasyPayCustomMethods', 'if isNative && strings.EqualFold(supportedType, paymentchannels.BepusdtPaymentType) {'),
        ('CreateProviderInstance', 'if err := validateEasyPayNativeInstance(req.Config, typesStr, req.PaymentMode, req.RefundEnabled); err != nil {'),
        ('UpdateProviderInstance', 'if req.PaymentMode != nil {'),
        ('validateEasyPayCustomMethods', 'if err != nil {'),
        ('validateEasyPayCustomMethods', 'if isNative && strings.TrimSpace(config["customMethods"]) != "" {'),
        ('UpdateProviderInstance', 'if req.RefundEnabled != nil {'),
    ),
    'backend/internal/service/payment_config_service.go': (
        ('UpdatePaymentConfig', 'if req.ChannelSettings != nil {'),
        ('UpdatePaymentConfig', 'if err != nil {'),
        ('GetPaymentConfig', 'if err != nil {'),
    ),
    'backend/internal/service/payment_fulfillment.go': (
        ('ensurePaymentSubscriptionAssigned', 'if err := subscriptioninventory.ConsumeForFulfillment(txCtx, txClient, o.ID); err != nil {'),
    ),
    'backend/internal/service/payment_order.go': (
        ('invokeProvider', 'if err := paymentchannels.NewOrderCoordinator(paymentOrderLoader{service: s}).RevalidateBeforeProvider('),
        ('CreateOrder', 'if req.PaymentNetwork != "" && req.PaymentType != paymentchannels.BepusdtPaymentType {'),
        ('CreateOrder', 'if preparation.OAuth != nil {'),
        ('CreateOrder', 'if _, cleanupErr := subscriptioninventory.TransitionPendingOrderAndRelease(ctx, s.entClient, order.ID, OrderStatusFailed); cleanupErr != nil {'),
        ('validateSubOrder', 'if err != nil {'),
        ('createOrderInTx', 'if plan != nil {'),
        ('createOrderInTx', 'if err != nil {'),
        ('buildWeChatOAuthRequiredResponse', 'if err != nil {'),
        ('buildPaymentOrderProviderSnapshot', 'if protocol, err := paymentchannels.NormalizeEasyPayProtocol(sel.Config[paymentchannels.EasyPayProtocolConfigKey]); err == nil {'),
        ('buildPaymentOrderProviderSnapshot', 'if protocol == paymentchannels.EasyPayProtocolBepusdt {'),
        ('buildPaymentOrderProviderSnapshot', 'if network := strings.TrimSpace(req.PaymentNetwork); network != "" {'),
        ('buildPaymentOrderProviderSnapshot', 'if mapped, ok := paymentchannels.BepusdtNetworkByCode(network); ok {'),
        ('buildWeChatPaymentOAuthStartURL', 'if providerKey := strings.TrimSpace(req.ProviderKey); providerKey != "" {'),
        ('buildWeChatPaymentOAuthStartURL', 'if paymentContextToken = strings.TrimSpace(paymentContextToken); paymentContextToken != "" {'),
    ),
    'backend/internal/service/payment_refund.go': (
        ('RollbackRefund', 'if err != nil {'),
        ('RollbackRefund', 'if p.SubscriptionTermSnapshot != nil {'),
        ('applyRefundFinalDeduction', 'if err := s.subscriptionSvc.FinalizeSubscriptionRefundDeduction(ctx, p.SubscriptionID, -p.SubDaysToDeduct); err != nil {'),
    ),
    'backend/internal/service/payment_resume_service.go': (
        ('CreateWeChatPaymentResumeToken', 'if err := s.ensureSigningKey(); err != nil {'),
        ('CreateWeChatPaymentResumeToken', 'if err != nil {'),
        ('ParseWeChatPaymentResumeToken', 'if claims.TokenType != paymentchannels.WeChatPaymentResumeTokenType {'),
        ('ParseWeChatPaymentResumeToken', 'if err != nil {'),
    ),
    'backend/internal/service/subscription_service.go': (
        ('assignSubscriptionWithReuse', 'if err := s.updateExistingSubscriptionTerm(ctx, sub.ID, validityDays, input.Notes, input.CycleSourceType, input.CycleSourceRef, input.AllowBulkQuotaReset, true); err != nil {'),
        ('EnsureWindowMaintenance', 'if repo, ok := s.userSubRepo.(UserSubscriptionCustomRepository); ok {'),
        ('EnsureWindowMaintenance', 'if err != nil {'),
        ('detectAssignSemanticConflict', 'if existing.ManualBulkQuotaResetEnabled != input.AllowBulkQuotaReset {'),
        ('ValidateAndCheckLimits', 'if subscriptionquota.NeedsAdvance(sub.CurrentCycleEndsAt, sub.ExpiresAt, now) {'),
        ('ExtendSubscription', 'if repo, ok := s.userSubRepo.(UserSubscriptionCustomRepository); ok {'),
        ('ExtendSubscription', 'if err != nil {'),
        ('ExtendSubscription', 'if s.billingCacheService != nil {'),
        ('assignOrExtendSubscription', 'if err := s.updateExistingSubscriptionTerm(ctx, existingSub.ID, validityDays, input.Notes, input.CycleSourceType, input.CycleSourceRef, input.AllowBulkQuotaReset, false); err != nil {'),
        ('updateExistingSubscriptionTerm', 'if repo, ok := s.userSubRepo.(UserSubscriptionCustomRepository); ok {'),
        ('updateExistingSubscriptionTerm', 'if s.now != nil {'),
        ('normalizeExpiredWindowsAt', 'if subscriptionquota.NeedsAdvance(sub.CurrentCycleEndsAt, sub.ExpiresAt, now) {'),
        ('AdminResetQuota', 'if repo, ok := s.userSubRepo.(UserSubscriptionCustomRepository); ok {'),
        ('AdminResetQuota', 'if err != nil {'),
    ),
    'frontend/src/components/admin/monitor/MonitorFormDialog.vue': (
        ('handleSubmit', 'if (groupRateError) {'),
    ),
    'frontend/src/components/common/DataTable.vue': (
        ('toggleRowSelection', 'if (!isRowSelectable(row)) return'),
    ),
    'frontend/src/components/payment/AmountInput.vue': (
        ('handleInput', 'if (!amountPattern.value.test(val)) return'),
    ),
    'frontend/src/components/payment/SubscriptionPlanCard.vue': (
        ('<top-level>', '<span v-if="soldOut" class="mt-1 inline-flex rounded-full bg-red-100 px-2 py-0.5 text-[11px] font-semibold text-red-700 dark:bg-red-900/30 dark:text-red-300">'),
    ),
    'frontend/src/components/payment/paymentFlow.ts': (
        ('buildCreateOrderPayload', 'if (input.paymentNetwork?.trim()) {'),
        ('buildCreateOrderPayload', 'if (input.providerKey?.trim()) {'),
    ),
    'frontend/src/components/user/monitor/MonitorCard.vue': (
        ('<top-level>', 'v-if="typeof item.group_rate_multiplier === \'number\'"'),
    ),
    'frontend/src/features/channel-monitor-v2/RelayPulseMatrix.vue': (
        ('onMatrixWheel', 'if (!pulse) return'),
    ),
    'frontend/src/views/admin/GroupsView.vue': (
        ('handleCreateGroup', 'if (minimumBalance === null) {'),
        ('handleEdit', 'for (const accountID of editCodexManifestConfig.value.account_ids) {'),
        ('handleEdit', 'try {'),
        ('handleEdit', 'if (account?.name) {'),
        ('handleEdit', '} catch {'),
        ('handleUpdateGroup', 'if (minimumBalance === null) {'),
        ('<top-level>', '<div v-if="copyAccountsGroupOptions.length > 0">'),
        ('<top-level>', 'v-if="editModelsListState.enabled"'),
        ('<top-level>', 'v-if="!editModelsListLoading && editModelsListState.items.length > 0"'),
        ('<top-level>', '<p v-if="editModelsListLoading" class="text-xs text-gray-500 dark:text-gray-400">'),
        ('<top-level>', 'v-else-if="editModelsListState.items.length === 0"'),
        ('<top-level>', 'v-for="(item, index) in editModelsListState.items"'),
        ('<top-level>', 'v-if="editForm.platform === \'openai\' && editingGroup"'),
        ('<top-level>', 'v-if="createModelsListState.enabled"'),
        ('<top-level>', 'v-if="!createModelsListLoading && createModelsListState.items.length > 0"'),
        ('<top-level>', '<p v-if="createModelsListLoading" class="text-xs text-gray-500 dark:text-gray-400">'),
        ('<top-level>', 'v-else-if="createModelsListState.items.length === 0"'),
        ('<top-level>', 'v-for="(item, index) in createModelsListState.items"'),
        ('<top-level>', 'if (!modelsListCandidatesTracker.isCurrent(requestID, request)) {'),
        ('<top-level>', 'if (modelsListCandidatesTracker.isCurrent(requestID, request)) {'),
        ('<top-level>', 'if (!modelsListCandidatesTracker.isCurrent(requestID, request)) {'),
        ('<top-level>', 'if (!loadCandidates) {'),
    ),
    'frontend/src/views/admin/SettingsView.vue': (
        ('saveSettings', 'if ('),
        ('<top-level>', 'v-if="form.payment_enabled"'),
    ),
    'frontend/src/views/admin/affiliates/AdminAffiliateRecordsTable.vue': (
        ('<top-level>', 'v-if="props.type === \'rebates\'"'),
        ('<top-level>', 'v-if="props.type === \'rebates\'"'),
        ('<top-level>', '<div v-if="row.reversed_at" class="text-xs text-gray-500 dark:text-dark-400">'),
        ('<top-level>', '<div v-if="row.reversed_by_user_id" class="text-xs text-gray-500 dark:text-dark-400">'),
        ('<top-level>', '<div v-if="row.reversal_reason" class="max-w-48 truncate text-xs text-gray-500 dark:text-dark-400" :title="row.reversal_reason">'),
        ('<top-level>', '<div v-if="row.rebate_status === \'reversed\' && row.snapshot_available" class="max-w-64 text-xs text-gray-500 dark:text-dark-400">'),
        ('<top-level>', '<div v-else-if="row.rebate_status === \'reversed\'" class="text-xs text-amber-600 dark:text-amber-400">'),
    ),
    'frontend/src/views/admin/groupModelAllowlist.ts': (
        ('<top-level>', "if (!entry) return 'empty'"),
        ('<top-level>', "if (entry.slice(0, -1).includes('*')) return 'invalid_wildcard'"),
        ('<top-level>', "if (state.items.some(item => item.id.toLowerCase() === entry.toLowerCase()) || state.savedModels.some(model => model.toLowerCase() === entry.toLowerCase())) return 'duplicate'"),
    ),
    'frontend/src/views/admin/orders/AdminPaymentPlansView.vue': (
        ('toggleForSale', 'if (!plan.for_sale && isPlanSoldOut(plan) && !canListSoldOutPlan(plan)) {'),
    ),
    'frontend/src/views/admin/orders/PlanEditDialog.vue': (
        ('buildPlanPayload', 'if (!props.plan) {'),
        ('buildPlanPayload', 'if (forSaleDirty.value) payload.for_sale = planForm.for_sale'),
        ('buildPlanPayload', 'if (remainingQuantityDirty.value) payload.remaining_quantity = inventoryQuantityValue(remainingQuantityInput.value)'),
        ('buildPlanPayload', 'if (planForm.sold_out_action !== initialSoldOutAction.value) payload.sold_out_action = planForm.sold_out_action'),
        ('buildPlanPayload', 'if (planForm.allow_existing_user_renewal !== initialAllowExistingUserRenewal.value) payload.allow_existing_user_renewal = planForm.allow_existing_user_renewal'),
        ('buildPlanPayload', 'if (planForm.renewal_grace_days !== initialRenewalGraceDays.value) payload.renewal_grace_days = planForm.renewal_grace_days'),
        ('handleSavePlan', 'if (remainingQuantityError.value) {'),
        ('handleSavePlan', 'if (renewalGraceDaysError.value) {'),
    ),
    'frontend/src/views/user/KeysView.vue': (
        ('loadApiKeys', 'if (!options.preserveSelection) {'),
        ('onFilterChange', 'if (bulkActionBusy.value) return'),
        ('<top-level>', 'v-if="(option as unknown as GroupOption).balanceRequirement"'),
        ('<top-level>', '<span v-if="option" class="flex min-w-0 items-center">'),
        ('<top-level>', 'v-if="option.balanceRequirement"'),
        ('<top-level>', 'v-if="row.group && balanceRequirementForGroup(row.group.id)"'),
        ('handlePageChange', 'if (bulkActionBusy.value) return'),
        ('handlePageSizeChange', 'if (bulkActionBusy.value) return'),
        ('handleSort', 'if (bulkActionBusy.value) return'),
        ('changeGroup', 'if (newGroupId !== null && balanceRequirementForGroup(newGroupId)) return'),
        ('changeGroup', '} catch (error: unknown) {'),
    ),
    'frontend/src/views/user/PaymentView.vue': (
        ('<top-level>', 'if (checkout.value.balance_disabled && subscriptionEnabled.value) {'),
        ('<top-level>', '<div v-if="enabledChannelIds.length === 0" class="card py-16 text-center">'),
        ('<top-level>', '<div v-if="enabledChannelIds.length >= 1" class="card p-6">'),
        ('<top-level>', 'if (purchasablePlans.length === 1) {'),
        ('<top-level>', '} else if (groupPlans.length > 0) {'),
        ('selectPlan', 'if (!isPlanPurchasable(plan)) {'),
        ('selectPlanFromModal', 'if (!isPlanPurchasable(plan)) {'),
        ('confirmSubscribe', 'if (!isPlanPurchasable(selectedPlan.value)) {'),
        ('<top-level>', '<div v-if="enabledChannelIds.length >= 1" class="card p-6">'),
        ('<top-level>', "if (orderType === 'subscription' && !options.isResume) {"),
        ('<top-level>', 'if (!isPlanPurchasable(plan)) {'),
        ('<top-level>', 'if (availabilityError) {'),
        ('<top-level>', 'if (selectedPlan.value?.id === planId) selectedPlan.value = null'),
        ('<top-level>', "} else if (apiErr.reason === 'TOO_MANY_PENDING') {"),
        ('<top-level>', 'if (restoredChannel) {'),
        ('<top-level>', 'if (enabledChannelIds.value.length) {'),
    ),
    'frontend/src/views/user/SubscriptionsView.vue': (
        ('<top-level>', 'v-if="subscription.status === \'active\' || subscription.status === \'expired\'"'),
    ),
}
for _path, _control in _v025_baseline_control_approvals.items():
    BASELINE_DELEGATE_VIEW_CONTROL[(_v025_vendor_commit, _path)] = _control
_v025_baseline_orchestration_approvals: dict[str, tuple[tuple[str, str], ...]] = {
    'backend/internal/handler/gemini_v1beta_handler.go': (
        ('GeminiV1BetaListModels', 'filterAndWriteModels(antigravity.FallbackGeminiModelsList(), service.PlatformAntigravity)'),
        ('GeminiV1BetaListModels', 'filterAndWriteModels(gemini.FallbackModelsList(), service.PlatformGemini)'),
        ('GeminiV1BetaListModels', 'filterAndWriteModels(gemini.FallbackModelsList(), service.PlatformGemini)'),
        ('customGeminiModelsList', 'models = append(models, gemini.FallbackModel(modelID))'),
    ),
    'backend/internal/service/openai_gateway_scheduling.go': (
        ('resolveOpenAIAccountModelForAccess', 'upstreamModel := resolveOpenAIForwardModel(account, baseModel, groupmodelaccess.FallbackModel(ctx))'),
    ),
}
for _path, _orchestration in _v025_baseline_orchestration_approvals.items():
    BASELINE_DELEGATE_VIEW_ORCHESTRATION[(_v025_vendor_commit, _path)] = _orchestration

# Official v0.2.7 does not change the reviewed Custom bridge intent. Start from
# the exact v0.2.5 call/control/orchestration surface and let the structural
# validator fail closed for any path whose new official baseline changes that
# delta. Such paths must be reviewed and overridden explicitly below.
_v027_vendor_commit = "aea725f2ea644d5592d0bbb1d63b607efa7e200a"
for _path, _calls in _v025_baseline_call_approvals.items():
    BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v027_vendor_commit, _path)] = _calls
for _path, _control in _v025_baseline_control_approvals.items():
    BASELINE_DELEGATE_VIEW_CONTROL[(_v027_vendor_commit, _path)] = _control
for _path, _orchestration in _v025_baseline_orchestration_approvals.items():
    BASELINE_DELEGATE_VIEW_ORCHESTRATION[(_v027_vendor_commit, _path)] = _orchestration

# v0.2.7 moves the Gemini fallback list construction, model-name trimming, and
# dynamic upstream model merge into the official implementation. The candidate
# adds only the reviewed Custom allowlist/filtering calls.
_v027_gemini_models_path = "backend/internal/handler/gemini_v1beta_handler.go"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v027_vendor_commit,
    _v027_gemini_models_path,
)] = _reviewed_baseline_delta(
    _v025_baseline_call_approvals[_v027_gemini_models_path],
    remove=(
        ("GeminiV1BetaListModels", "gemini.FallbackModelsList"),
        ("GeminiV1BetaListModels", "gemini.FallbackModelsList"),
        ("filterUpstreamGeminiModelsBody", "strings.TrimPrefix"),
    ),
    add=(
        ("GeminiV1BetaListModels", "apiKey.Group.ModelAllowlistEnabled"),
        ("GeminiV1BetaListModels", "apiKey.Group.ModelAllowlistEnabled"),
        ("GeminiV1BetaListModels", "filterUpstreamGeminiModelsBody"),
    ),
)
_v027_antigravity_gemini_path = "backend/internal/service/antigravity_gateway_gemini.go"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v027_vendor_commit,
    _v027_antigravity_gemini_path,
)] = _reviewed_baseline_delta(
    _v025_baseline_call_approvals[_v027_antigravity_gemini_path],
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v027_vendor_commit,
    _v027_gemini_models_path,
)] = _reviewed_baseline_delta(
    _v025_baseline_control_approvals[_v027_gemini_models_path],
    add=(
        ("GeminiV1BetaListModels", "if h.gatewayService != nil {"),
        ("GeminiV1BetaListModels", "if h.gatewayService != nil {"),
        ("GeminiV1BetaListModels", "for _, id := range agModelIDs {"),
        ("GeminiV1BetaListModels", "if filtered, dropped, ok := filterUpstreamGeminiModelsBody(res.Body, apiKey.Group.ModelAllowlist); ok && dropped {"),
        ("GeminiV1BetaListModels", "if len(agModels) > 0 {"),
        ("GeminiV1BetaListModels", "if merged, ok := appendUpstreamGeminiModels(res.Body, agModels); ok {"),
        ("GeminiV1BetaListModels", "if res.StatusCode == http.StatusOK && len(agModels) > 0 {"),
    ),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v027_vendor_commit,
    _v027_antigravity_gemini_path,
)] = _reviewed_baseline_delta(
    _v025_baseline_control_approvals[_v027_antigravity_gemini_path],
    add=(("ForwardGemini", "if !variantResolved {"),),
)
BASELINE_DELEGATE_VIEW_ORCHESTRATION[(
    _v027_vendor_commit,
    _v027_gemini_models_path,
)] = _reviewed_baseline_delta(
    _v025_baseline_orchestration_approvals[_v027_gemini_models_path],
    remove=(
        ("GeminiV1BetaListModels", "filterAndWriteModels(antigravity.FallbackGeminiModelsList(), service.PlatformAntigravity)"),
        ("GeminiV1BetaListModels", "filterAndWriteModels(gemini.FallbackModelsList(), service.PlatformGemini)"),
        ("GeminiV1BetaListModels", "filterAndWriteModels(gemini.FallbackModelsList(), service.PlatformGemini)"),
    ),
)

# v0.2.7 changes invalid amount handling from an early return to a block that
# restores the previous valid value. Keep that official control-flow shape
# while the Custom regex remains currency-precision aware.
_v027_amount_input_path = "frontend/src/components/payment/AmountInput.vue"
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v027_vendor_commit,
    _v027_amount_input_path,
)] = _reviewed_baseline_delta(
    _v025_baseline_control_approvals[_v027_amount_input_path],
    remove=(("handleInput", "if (!amountPattern.value.test(val)) return"),),
    add=(("handleInput", "if (!amountPattern.value.test(val)) {"),),
)

# Official v0.2.8 rewrites Responses conversion around the final mapped model.
# Preserve the Custom post-conversion effort fallback as one explicit call in
# the exact Vendor v0.2.8 baseline approval surface.
_v028_vendor_commit = "fd80b08c90b55edcad5b00171b53f08721d30da1"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v028_vendor_commit, "backend/internal/service/gateway_forward_as_responses.go")] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/gateway_forward_as_responses.go"
    ],
    add=(("ForwardAsResponses", "ApplyThinkingEnabledFallback"),),
)
BASELINE_DELEGATE_VIEW_CONTROL[(_v028_vendor_commit, "backend/internal/service/gateway_forward_as_responses.go")] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/service/gateway_forward_as_responses.go"
    ],
    add=(("ForwardAsResponses", "if reasoningEffort == nil {"),),
)

# v0.2.17 changes the exact Vendor surface of several retained Custom bridges.
# Keep these approvals bound to the official commit; historical snapshots remain
# valid for their original baselines.
_v0217_vendor_commit = "060d0160417782cd962a0c7f460f6cd4565d4916"
BASELINE_UPGRADE_NEW_BRIDGE_FUNCTIONS: dict[tuple[str, str], frozenset[str]] = {
    (_v0217_vendor_commit, "backend/internal/service/payment_refund.go"): frozenset({
        "validHeldSubscriptionSnapshot",
    }),
}
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0217_vendor_commit, "backend/internal/handler/gateway_handler.go",
)] = (
    ("billingErrorDetails", "pkgerrors.Message"),
    ("billingErrorDetails", "pkgerrors.Reason"),
)
for _path, _calls in {
    "backend/internal/payment/provider/easypay.go": (
        ("ConfirmNotification", "client.Info"),
        ("ConfirmNotification", "e.apiBase"),
        ("ConfirmNotification", "fmt.Errorf"),
        ("ConfirmNotification", "fmt.Errorf"),
        ("ConfirmNotification", "math.Abs"),
        ("ConfirmNotification", "paymentchannels.IsBepusdtNativeConfig"),
        ("ConfirmNotification", "paymentchannels.NewBepusdtClient"),
    ),
    "backend/internal/service/openai_gateway_messages.go": (
        ("ForwardAsAnthropic", "String"),
        ("ForwardAsAnthropic", "applyOpenAICompatModelNormalization"),
        ("ForwardAsAnthropic", "gjson.GetBytes"),
        ("ForwardAsAnthropic", "normalizeOpenAIModelForUpstream"),
        ("ForwardAsAnthropic", "resolveOpenAIForwardModel"),
    ),
    "backend/internal/service/payment_refund.go": (
        ("QueryAndFinalizeRefund", "fmt.Errorf"),
        ("QueryAndFinalizeRefund", "validHeldSubscriptionSnapshot"),
        ("markRefundPending", "fmt.Errorf"),
        ("markRefundPending", "validHeldSubscriptionSnapshot"),
        ("returnHeldRefundDeduction", "fmt.Errorf"),
        ("returnHeldRefundDeduction", "s.subscriptionSvc.RestoreSubscriptionTermAfterRefund"),
    ),
}.items():
    BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v0217_vendor_commit, _path)] = (
        _reviewed_baseline_delta(APPROVED_DELEGATE_VIEW_CALL_DELTAS[_path], add=_calls)
    )
for _path, _control in {
    "backend/internal/payment/provider/easypay.go": (
        ("ConfirmNotification", "if paymentchannels.IsBepusdtNativeConfig(e.config) {"),
        ("ConfirmNotification", "if err != nil {"),
        ("ConfirmNotification", "if err != nil {"),
        ("ConfirmNotification", "if info.Status != 2 || info.TradeID != n.TradeNo || info.OrderID != n.OrderID || math.Abs(info.Money-n.Amount) > easypayAmountTolerance {"),
    ),
    "backend/internal/service/payment_refund.go": (
        ("QueryAndFinalizeRefund", "if !validHeldSubscriptionSnapshot(pendingDetail.SubscriptionTermSnapshot, pendingDetail.SubscriptionID, o) {"),
        ("QueryAndFinalizeRefund", "if pendingDetail.DeductionHeld && pendingDetail.DeductionType == payment.DeductionTypeSubscription && pendingDetail.SubDaysDeducted > 0 {"),
        ("markRefundPending", "if subscriptionDeductionHeld &&"),
    ),
}.items():
    BASELINE_DELEGATE_VIEW_CONTROL[(_v0217_vendor_commit, _path)] = (
        _reviewed_baseline_delta(APPROVED_DELEGATE_VIEW_CONTROL[_path], add=_control)
    )

# v0.2.19 keeps response projection after idempotency replay and sends the new
# declared Gemini catalog through the existing Custom model policy filter.
_v0219_vendor_commit = "dece26153621959ccd7635814f4b2d08304e681a"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0219_vendor_commit, "backend/internal/handler/admin/subscription_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/admin/subscription_handler.go"
    ],
    remove=(("ResetQuota", "executeAdminIdempotentJSON"),),
    add=(
        ("ResetQuota", "executeAdminIdempotentJSONWithResponse"),
        ("ResetQuota", "adminSubscriptionResponse"),
    ),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0219_vendor_commit, "backend/internal/handler/gemini_v1beta_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/gemini_v1beta_handler.go"
    ],
    add=(("GeminiV1BetaListModels", "filterAndWriteModels"),),
)

# Official v0.2.20 keeps the raw Chat Completions bridge split between the
# existing Custom Sol/model-access checks and the new generic GPT-6.1 check.
# Bind the generic error-reporting calls to the exact official baseline.
_v0220_vendor_commit = "dab829a4e9b7d1cc307189aea8b0319eb29e29d0"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v0220_vendor_commit,
    "backend/internal/service/openai_gateway_chat_completions_raw.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/openai_gateway_chat_completions_raw.go"
    ],
    add=(
        ("forwardAsRawChatCompletionsWithStartTime", "err.Error"),
        ("forwardAsRawChatCompletionsWithStartTime", "writeChatCompletionsError"),
    ),
)

BASELINE_DELEGATE_VIEW_CALL_DELTAS[(_v0220_vendor_commit,
    "backend/internal/service/openai_gateway_messages.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/openai_gateway_messages.go"
    ],
    add=(
        ("ForwardAsAnthropic", "err.Error"),
        ("ForwardAsAnthropic", "writeAnthropicError"),
    ),
)

# Official v0.2.24 expands Anthropic model listings with long-context
# variants. The Custom nil-guarded gateway models path absorbs the official
# control flow verbatim; bind that shape to the exact vendor baseline.
_v0224_vendor_commit = "5c2982a81b46e2142d0143d2f83c1ce9c4da1d24"
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v0224_vendor_commit,
    "backend/internal/handler/gateway_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/gateway_handler.go"
    ],
    add=(
        ("Models", "if platform == service.PlatformAnthropic {"),
        ("Models", "if apiKey != nil {"),
        ("Models", "if group != nil && group.ModelAllowlistEnabled() {"),
        ("Models", "} else if len(source) == 0 {"),
        (
            "Models",
            "if len(availableModels) > 0 || len(expanded) > len(source) || (group != nil && group.ModelAllowlistEnabled()) {",
        ),
    ),
)

# Official v0.2.24 merges main with the post-merge budget records unchanged.
# The EPUSDT GMPay native protocol extends the EasyPay bridge with a one-line
# delegation per provider method; the webhook acknowledges GMPay JSON
# callbacks with the same plain "ok" as BEpusdt. Reviewed control flow:
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v0224_vendor_commit,
    "backend/internal/handler/payment_webhook_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/payment_webhook_handler.go"
    ],
    add=(
        ("handleNotify", "if notification != nil {"),
        ("handleNotify", "switch notification.Metadata[\"protocol\"] {"),
    ),
)
# EPUSDT GMPay native protocol: the EasyPay provider delegates each GMPay
# branch with one call into internal/custom/gmpayprovider plus the protocol
# predicate; configuration validation stays in paymentchannels.
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0224_vendor_commit,
    "backend/internal/payment/provider/easypay.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/payment/provider/easypay.go"
    ],
    add=(
        ("ConfirmNotification", "e.apiBase"),
        ("ConfirmNotification", "gmpayprovider.ConfirmNotification"),
        ("ConfirmNotification", "paymentchannels.IsGmpayConfig"),
        ("CreatePayment", "e.apiBase"),
        ("CreatePayment", "gmpayprovider.CreatePayment"),
        ("CreatePayment", "paymentchannels.IsGmpayConfig"),
        ("NewEasyPay", "paymentchannels.ParseGmpayNetworks"),
        ("NewEasyPay", "paymentchannels.ValidateGmpayRequiredConfig"),
        ("QueryOrder", "gmpayprovider.QueryOrder"),
        ("QueryOrder", "paymentchannels.IsGmpayConfig"),
        ("Refund", "paymentchannels.IsGmpayConfig"),
        ("SupportedTypes", "paymentchannels.IsGmpayConfig"),
        ("VerifyNotification", "gmpayprovider.VerifyNotification"),
        ("VerifyNotification", "paymentchannels.IsGmpayConfig"),
    ),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v0224_vendor_commit,
    "backend/internal/payment/provider/easypay.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/payment/provider/easypay.go"
    ],
    add=(
        ("ConfirmNotification", "if paymentchannels.IsGmpayConfig(e.config) {"),
        ("CreatePayment", "if paymentchannels.IsGmpayConfig(e.config) {"),
        ("NewEasyPay", "if _, err := paymentchannels.ParseGmpayNetworks(config[paymentchannels.GmpayNetworksConfigKey]); err != nil {"),
        ("NewEasyPay", "if err := paymentchannels.ValidateGmpayRequiredConfig(config); err != nil {"),
        ("NewEasyPay", "switch protocol {"),
        ("NewEasyPay", "case paymentchannels.EasyPayProtocolBepusdt:"),
        ("NewEasyPay", "case paymentchannels.EasyPayProtocolGmpay:"),
        ("QueryOrder", "if paymentchannels.IsGmpayConfig(e.config) {"),
        ("Refund", "if paymentchannels.IsGmpayConfig(e.config) {"),
        ("SupportedTypes", "if paymentchannels.IsBepusdtNativeConfig(e.config) || paymentchannels.IsGmpayConfig(e.config) {"),
        ("VerifyNotification", "if paymentchannels.IsGmpayConfig(e.config) {"),
    ),
    remove=(
        ("NewEasyPay", "if protocol == paymentchannels.EasyPayProtocolBepusdt {"),
    ),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0224_vendor_commit,
    "backend/internal/service/payment_config_providers.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/payment_config_providers.go"
    ],
    add=(
        ("validateEasyPayNativeInstance", "paymentchannels.ValidateGmpayProviderMode"),
        ("validateEasyPayCustomMethods", "paymentchannels.IsNativeUsdtProtocol"),
    ),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0224_vendor_commit,
    "backend/internal/service/payment_fulfillment.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/payment_fulfillment.go"
    ],
    add=(
        ("confirmPayment", "validateGmpayPaymentBinding"),
        ("confirmPayment", "err.Error"),
        ("confirmPayment", "s.writeAuditLog"),
    ),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v0224_vendor_commit,
    "backend/internal/service/payment_fulfillment.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/service/payment_fulfillment.go"
    ],
    add=(
        ("confirmPayment", "if err := validateGmpayPaymentBinding(o, tradeNo, paid); err != nil {"),
    ),
)
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0224_vendor_commit,
    "backend/internal/service/payment_order.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/payment_order.go"
    ],
    add=(
        ("buildPaymentOrderProviderSnapshot", "paymentchannels.GmpayNetworkByCode"),
    ),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v0224_vendor_commit,
    "backend/internal/service/payment_order.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/service/payment_order.go"
    ],
    add=(
        ("buildPaymentOrderProviderSnapshot", "case paymentchannels.EasyPayProtocolBepusdt:"),
        ("buildPaymentOrderProviderSnapshot", "case paymentchannels.EasyPayProtocolGmpay:"),
        ("buildPaymentOrderProviderSnapshot", "switch protocol {"),
        ("buildPaymentOrderProviderSnapshot", "if mapped, ok := paymentchannels.GmpayNetworkByCode(network); ok {"),
    ),
)


# Reuse only the exact v0.2.24 rules for bridge sources unchanged in v0.2.25.
_v0225_vendor_commit = "348997267d756eab5729bb6b78a275a15d18796a"
for _rules in (BASELINE_DELEGATE_VIEW_CALL_DELTAS, BASELINE_DELEGATE_VIEW_CONTROL):
    for _bridge_path in (
        "backend/internal/handler/gateway_handler.go",
        "backend/internal/handler/payment_webhook_handler.go",
        "backend/internal/payment/provider/easypay.go",
        "backend/internal/service/payment_config_providers.go",
        "backend/internal/service/payment_fulfillment.go",
        "backend/internal/service/payment_order.go",
    ):
        _old_rules = _rules.get((_v0224_vendor_commit, _bridge_path))
        if _old_rules is not None:
            _rules[(_v0225_vendor_commit, _bridge_path)] = _old_rules


# Official v0.2.28 moved the Custom Gemini final-model guard into the renamed
# protocol-neutral forwarder, gave the no-account diagnosis a request-scoped
# cache whose key must separate Custom policies, made composite account pools
# reach the Gemini model list, and added a local Codex fallback manifest that
# must honor the final-model policy. Only these exact reviewed deltas are
# registered for the new Vendor identity; defaults and older baselines keep
# their exact scope.
_v0228_vendor_commit = "aa5d53fe81509314f371d53e3b3aa6495ac88b00"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0228_vendor_commit,
    "backend/internal/service/gemini_chat_completions_compat_service.go",
)] = _approved_call_deltas(
    ("forwardClaudeBodyAsOpenAI", {
        "enforceResolvedModelAccess": 1,
    }),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v0228_vendor_commit,
    "backend/internal/service/gemini_chat_completions_compat_service.go",
)] = (
    ("forwardClaudeBodyAsOpenAI", "if err := enforceResolvedModelAccess(ctx, c, mappedModel); err != nil {"),
)
for _model_availability_path in (
    "backend/internal/service/gateway_model_availability.go",
    "backend/internal/service/openai_gateway_model_availability.go",
):
    BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
        _v0228_vendor_commit,
        _model_availability_path,
    )] = _reviewed_baseline_delta(
        APPROVED_DELEGATE_VIEW_CALL_DELTAS[_model_availability_path],
        add=(
            ("DiagnoseModelAvailabilityForPlatform", "groupmodelaccess.AccessCacheKey"),
        ),
    )
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0228_vendor_commit,
    "backend/internal/handler/openai_codex_models_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/handler/openai_codex_models_handler.go"
    ],
    add=(
        ("writeLocalCodexModelsFallback", "service.CodexModelsManifestPolicyETag"),
        ("writeLocalCodexModelsFallback", "service.ApplyCodexModelsManifestPolicy"),
    ),
)
BASELINE_DELEGATE_VIEW_CONTROL[(
    _v0228_vendor_commit,
    "backend/internal/handler/openai_codex_models_handler.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CONTROL[
        "backend/internal/handler/openai_codex_models_handler.go"
    ],
    add=(
        (
            "writeLocalCodexModelsFallback",
            "if !configured || manifest == nil || !service.ApplyCodexModelsManifestPolicy(c, manifest) {",
        ),
    ),
)


# Official v0.2.29 adds one policy-denied error response to the raw Chat
# Completions forwarder for the GPT-6.3 persistent ceiling. The trusted Custom
# baseline already carries more calls of the same owner and callee, so the
# multiset delta cannot attribute that official call to the official increment.
# Register exactly this one reviewed official call for the new Vendor identity;
# defaults and older baselines keep their exact scope.
_v0229_vendor_commit = "b0d97176144fddc6e860a011bb43e10397650165"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0229_vendor_commit,
    "backend/internal/service/openai_gateway_chat_completions_raw.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/openai_gateway_chat_completions_raw.go"
    ],
    add=(
        ("forwardAsRawChatCompletionsWithStartTime", "writeChatCompletionsError"),
    ),
)


# Official v0.2.30 routes staged video_read requests to a dedicated bridge at the
# top of the OpenAI forwarder, before the existing Custom final-model guard. The
# reviewed Custom guard on that branch resolves the outbound model with the
# bridge's own resolver; register exactly those three reviewed Custom calls for
# the new Vendor identity. Defaults and older baselines keep their exact scope.
_v0230_vendor_commit = "bbdd6de93857a7c3c1a678488f9a963ba4406896"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0230_vendor_commit,
    "backend/internal/service/openai_gateway_forward.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/openai_gateway_forward.go"
    ],
    add=(
        ("Forward", "String"),
        ("Forward", "gjson.GetBytes"),
        ("Forward", "resolveOpenAIForwardMappedModels"),
    ),
)


# The final reasoning ceiling in v0.2.33 adds one more official denial
# with the same owner and callee as the v0.2.29 change.
_v0233_vendor_commit = "efc24fdc0bc22376cb0c5652960c4637269155b9"
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0233_vendor_commit,
    "backend/internal/service/openai_gateway_chat_completions_raw.go",
)] = _reviewed_baseline_delta(
    APPROVED_DELEGATE_VIEW_CALL_DELTAS[
        "backend/internal/service/openai_gateway_chat_completions_raw.go"
    ],
    add=(("forwardAsRawChatCompletionsWithStartTime", "writeChatCompletionsError"),),
)


# v0.2.33 applies user thresholds to counted OpenAI safety events.
BASELINE_DELEGATE_VIEW_CALL_DELTAS[(
    _v0233_vendor_commit,
    "backend/internal/service/content_moderation_openai_safety.go",
)] = (("RecordOpenAISafetyEvent", "effectiveContentModerationConfigForUser"),)


# v0.2.34 shares policy attribution between the Gin and explicit-context paths.
_v0234_vendor_commit = "73c6954c498473e98a166d2143d5653dae8458d3"
_v0234_no_account = (_v0234_vendor_commit, "backend/internal/handler/no_account_error.go")
BASELINE_DELEGATE_VIEW_CALL_DELTAS[_v0234_no_account] = (
    ("classifyNoAccountErrorWithContext", "service.MarkOpsClientBusinessLimited"),
)
BASELINE_DELEGATE_VIEW_CONTROL[_v0234_no_account] = (
    ("classifyNoAccountErrorFromGin", "if c != nil && c.Request != nil {"),
    ("classifyNoAccountErrorWithContext", "if c != nil {"),
    ("classifyNoAccountErrorWithContext", "if classification.LocalPolicyDenied {"),
    ("classifyNoAccountErrorWithContext", "} else if classification.ModelNotFound {"),
)


FUNCTION_START_PATTERNS = (


    re.compile(
        r"^\s*func\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_]\w*)\s*\(",
        re.MULTILINE,
    ),
    re.compile(
        r"^\s*(?:export\s+)?(?:async\s+)?function\s+"
        r"(?P<name>[A-Za-z_$][\w$]*)\s*\(",
        re.MULTILINE,
    ),
    re.compile(
        r"^\s*(?:export\s+)?(?:const|let)\s+(?P<name>[A-Za-z_$][\w$]*)"
        r"(?:\s*:[^=\n]+)?\s*=\s*(?:async\s+)?(?:\([^\n]*?\)|[A-Za-z_$][\w$]*)"
        r"\s*=>\s*\{",
        re.MULTILINE,
    ),
    re.compile(
        r"^\s*(?:export\s+)?(?:const|let)\s+(?P<name>[A-Za-z_$][\w$]*)"
        r"(?:\s*:[^=\n]+)?\s*=\s*\w+\s*\(\s*(?:async\s+)?"
        r"(?:\([^\n]*?\)|[A-Za-z_$][\w$]*)\s*=>\s*\{",
        re.MULTILINE,
    ),
)


class ContractError(RuntimeError):
    pass


@dataclass(frozen=True)
class ContractRow:
    path: str
    kind: str
    shadow_required: bool
    additions: int
    deletions: int
    budget_overrides: tuple[tuple[str, int, int], ...]


@dataclass(frozen=True)
class FunctionBlock:
    name: str
    start_line: int
    end_line: int


def run_git(repo: Path, *args: str, text: bool = True) -> str | bytes:
    run_options: dict[str, object] = {
        "check": False,
        "capture_output": True,
        "text": text,
    }
    if text:
        run_options.update(encoding="utf-8", errors="replace")
    result = subprocess.run(["git", "-C", str(repo), *args], **run_options)
    if result.returncode != 0:
        stderr = result.stderr if text else result.stderr.decode("utf-8", "replace")
        raise ContractError(f"git {' '.join(args)} failed: {stderr.strip()}")
    return result.stdout


def load_tsv(path: Path, expected_header: list[str]) -> list[dict[str, str]]:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if reader.fieldnames != expected_header:
                raise ContractError(f"invalid TSV header: {path}")
            rows = []
            for line_number, row in enumerate(reader, 2):
                normalized = {key: (value or "").rstrip("\r") for key, value in row.items()}
                if any(not normalized[key] for key in expected_header):
                    raise ContractError(f"empty field in {path}:{line_number}")
                rows.append(normalized)
            return rows
    except OSError as error:
        raise ContractError(f"cannot read {path}: {error}") from error


def load_contract(path: Path) -> list[ContractRow]:
    rows = load_tsv(path, CONTRACT_HEADER)
    result: list[ContractRow] = []
    for row in rows:
        if row["kind"] not in ALLOWED_KINDS:
            raise ContractError(f"invalid thin bridge kind for {row['path']}: {row['kind']}")
        if row["shadow_required"] not in {"true", "false"}:
            raise ContractError(f"invalid shadow_required for {row['path']}")
        try:
            additions = int(row["approved_additions"])
            deletions = int(row["approved_deletions"])
        except ValueError as error:
            raise ContractError(f"invalid line budget for {row['path']}") from error
        if additions < 0 or deletions < 0:
            raise ContractError(f"negative line budget for {row['path']}")
        budget_overrides: list[tuple[str, int, int]] = []
        seen_override_commits: set[str] = set()
        override_value = row["baseline_budget_overrides"]
        if override_value != "-":
            for item in override_value.split(","):
                fields = item.split(":")
                if len(fields) != 3 or not re.fullmatch(r"[0-9a-f]{40}", fields[0]):
                    raise ContractError(f"invalid baseline budget override for {row['path']}")
                try:
                    override_additions = int(fields[1])
                    override_deletions = int(fields[2])
                except ValueError as error:
                    raise ContractError(f"invalid baseline budget override for {row['path']}") from error
                if override_additions < 0 or override_deletions < 0:
                    raise ContractError(f"negative baseline budget override for {row['path']}")
                if fields[0] in seen_override_commits:
                    raise ContractError(f"duplicate baseline budget override for {row['path']}: {fields[0]}")
                seen_override_commits.add(fields[0])
                budget_overrides.append((fields[0], override_additions, override_deletions))
        result.append(ContractRow(
            path=row["path"],
            kind=row["kind"],
            shadow_required=row["shadow_required"] == "true",
            additions=additions,
            deletions=deletions,
            budget_overrides=tuple(budget_overrides),
        ))
    paths = [row.path for row in result]
    if paths != sorted(paths):
        raise ContractError("thin bridge contract paths must be sorted")
    if len(paths) != len(set(paths)):
        raise ContractError("thin bridge contract contains duplicate paths")
    return result


def load_thin_bridge_paths(ledger: Path) -> set[str]:
    rows = load_tsv(
        ledger,
        [
            "path", "initial_status", "decision", "expected_status", "category",
            "base_blob", "final_blob", "shadow_source", "shadow_target",
            "verification", "reason",
        ],
    )
    return {
        row["path"]
        for row in rows
        if row["category"] in {"official-thin-bridge", "official-thin-bridge-preflight"}
    }


def load_shadow_map(path: Path) -> dict[str, set[str]]:
    relations: dict[str, set[str]] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as error:
        raise ContractError(f"cannot read {path}: {error}") from error
    for line_number, raw in enumerate(lines, 1):
        line = raw.rstrip("\r")
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 2 or not fields[0] or not fields[1]:
            raise ContractError(f"invalid shadow map row at {path}:{line_number}")
        sources = {item for item in fields[0].split("|") if item and item != "@removed"}
        targets = {item for item in fields[1].split("|") if item and item != "@removed"}
        for source in sources:
            relations.setdefault(source, set()).update(targets)
    return relations


@lru_cache(maxsize=8)
def bridge_contents(repo: Path, ref: str, paths: tuple[str, ...]) -> dict[str, bytes]:
    entries = tree(repo, ref)
    return blobs(repo, (entries[p] for p in paths if p in entries))


def candidate_file(repo: Path, candidate_tree: str, path: str) -> str:
    oid = tree(repo, candidate_tree).get(path)
    if not oid:
        raise ContractError(f"missing bridge file: {path}")
    paths = _bridge_paths if path in _bridge_paths else (path,)
    return bridge_contents(repo, candidate_tree, paths)[oid].decode("utf-8", "replace")


def ref_path_exists(repo: Path, ref: str, path: str) -> bool:
    return path in tree(repo, ref)


target_exists = ref_path_exists
_bridge_paths: tuple[str, ...] = ()


@lru_cache(maxsize=4)
def diff_stats(repo: Path, baseline: str, candidate_tree: str, paths: tuple[str, ...]):
    output = run_git(repo, "diff", "--numstat", "-z", "--no-renames",
                     baseline, candidate_tree, "--", *paths)
    stats = {}
    for line in output.split("\0"):
        if not line:
            continue
        additions, deletions, path = line.split("\t", 2)
        if path in stats or path not in paths or "-" in (additions, deletions):
            raise ContractError(f"thin bridge has unsupported binary or renamed diff: {path}")
        stats[path] = int(additions), int(deletions)
    return stats


def line_counts(repo: Path, baseline: str, candidate_tree: str, path: str) -> tuple[int, int]:
    paths = _bridge_paths if path in _bridge_paths else (path,)
    return diff_stats(repo, baseline, candidate_tree, paths).get(path, (0, 0))


@lru_cache(maxsize=8)
def zero_context_diff(repo: Path, baseline: str, candidate_tree: str, path: str) -> str:
    return run_git(repo, "diff", "--unified=0", "--no-ext-diff", "--no-renames",
                   baseline, candidate_tree, "--", path)


def added_lines(repo: Path, baseline: str, candidate_tree: str, path: str) -> list[str]:
    output = zero_context_diff(repo, baseline, candidate_tree, path)
    assert isinstance(output, str)
    return [line[1:] for line in output.splitlines() if line.startswith("+") and not line.startswith("+++")]


def added_line_numbers(repo: Path, baseline: str, candidate_tree: str, path: str) -> set[int]:
    output = zero_context_diff(repo, baseline, candidate_tree, path)
    assert isinstance(output, str)
    result: set[int] = set()
    candidate_line: int | None = None
    for line in output.splitlines():
        if line.startswith("@@"):
            match = re.search(r"\+(\d+)(?:,\d+)?", line)
            candidate_line = int(match.group(1)) if match else None
            continue
        if candidate_line is None or line.startswith(("diff ", "index ", "---", "+++")):
            continue
        if line.startswith("+"):
            result.add(candidate_line)
            candidate_line += 1
        elif line.startswith("-") or line.startswith("\\"):
            continue
        else:
            candidate_line += 1
    return result


def matching_brace(content: str, opening: int) -> int | None:
    depth = 0
    index = opening
    quote = ""
    escaped = False
    line_comment = False
    block_comment = False
    while index < len(content):
        char = content[index]
        next_char = content[index + 1] if index + 1 < len(content) else ""
        if line_comment:
            if char == "\n":
                line_comment = False
            index += 1
            continue
        if block_comment:
            if char == "*" and next_char == "/":
                block_comment = False
                index += 2
            else:
                index += 1
            continue
        if quote:
            if escaped:
                escaped = False
            elif char == "\\" and quote != "`":
                escaped = True
            elif char == quote:
                quote = ""
            index += 1
            continue
        if char == "/" and next_char == "/":
            line_comment = True
            index += 2
            continue
        if char == "/" and next_char == "*":
            block_comment = True
            index += 2
            continue
        if char in {'"', "'", "`"}:
            quote = char
            index += 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def function_blocks(content: str) -> list[FunctionBlock]:
    blocks: list[FunctionBlock] = []
    seen: set[tuple[int, str]] = set()
    for pattern in FUNCTION_START_PATTERNS:
        for match in pattern.finditer(content):
            identity = (match.start(), match.group("name"))
            if identity in seen:
                continue
            seen.add(identity)
            if content[match.start():match.end()].rstrip().endswith("{"):
                opening = content.rfind("{", match.start(), match.end())
            else:
                opening = content.find("{", match.end(), min(len(content), match.end() + 4096))
            if opening < 0:
                continue
            closing = matching_brace(content, opening)
            if closing is None:
                continue
            blocks.append(FunctionBlock(
                name=match.group("name"),
                start_line=content.count("\n", 0, match.start()) + 1,
                end_line=content.count("\n", 0, closing) + 1,
            ))
    return blocks


def containing_function(blocks: list[FunctionBlock], line_number: int) -> FunctionBlock | None:
    matches = [block for block in blocks if block.start_line <= line_number <= block.end_line]
    if not matches:
        return None
    return min(matches, key=lambda block: block.end_line - block.start_line)


def delegate_view_call_surface(content: str) -> Counter[tuple[str, str]]:
    """Return executable call-like references grouped by their owning function.

    This intentionally uses a small language-neutral lexer instead of external
    Go/Vue parsers. The reviewed allowlist is a positive delta from the exact
    Vendor baseline, so conservative matches in templates or interface method
    declarations remain stable and cannot create an unreviewed runtime call.
    """
    def executable_callees(fragment: str) -> list[str]:
        callees: list[str] = []
        for pattern in CALL_SURFACE_PATTERNS:
            for match in pattern.finditer(fragment):
                callee = match.group("callee")
                if callee in CALL_SURFACE_IGNORED or callee.rsplit(".", 1)[-1] in CALL_SURFACE_IGNORED:
                    continue
                callees.append(callee)
        return callees

    lines = content.splitlines()
    blocks = function_blocks(content)
    surface: Counter[tuple[str, str]] = Counter()
    for line_number, line in enumerate(lines, 1):
        if line.lstrip().startswith(("//", "#", "*")):
            continue
        block = containing_function(blocks, line_number)
        function_name = block.name if block else "<top-level>"
        declared_names = {
            match.group("name")
            for pattern in FUNCTION_START_PATTERNS
            for match in pattern.finditer(line)
        }
        for callee in executable_callees(line):
            if callee in declared_names:
                continue
            surface[(function_name, callee)] += 1

    detailed_computed_closings: set[int] = set()
    for match in COMPUTED_CALL_SURFACE_RE.finditer(content):
        line_number = content.count("\n", 0, match.start()) + 1
        line = lines[line_number - 1]
        if line.lstrip().startswith(("//", "#", "*")):
            continue
        block = containing_function(blocks, line_number)
        function_name = block.name if block else "<top-level>"
        owner = match.group("object") or ""
        key = " ".join(match.group("key").split())
        callee = f"{owner}[{key}]" if owner else f"[{key}]"
        surface[(function_name, callee)] += 1
        detailed_computed_closings.add(content.rfind("]", match.start(), match.end()))

    for match in COMPUTED_CALL_FALLBACK_RE.finditer(content):
        if match.start() in detailed_computed_closings:
            continue
        line_number = content.count("\n", 0, match.start()) + 1
        line = lines[line_number - 1]
        if line.lstrip().startswith(("//", "#", "*")):
            continue
        block = containing_function(blocks, line_number)
        function_name = block.name if block else "<top-level>"
        surface[(function_name, "[<computed>]")] += 1

    for match in VUE_EVENT_BINDING_RE.finditer(content):
        expression = " ".join(match.group("expression").split())
        if (
            not expression
            or executable_callees(expression)
            or COMPUTED_CALL_FALLBACK_RE.search(expression)
        ):
            continue
        binding = match.group("binding")
        if binding.startswith("v-on:"):
            binding = f"@{binding.removeprefix('v-on:')}"
        surface[(f"<template:{binding}>", expression)] += 1
    return surface


def validate_delegate_view_structure(
    row: ContractRow,
    baseline_commit: str,
    baseline_content: str,
    content: str,
    changed_lines: set[int],
    *,
    custom_baseline: bool = False,
    upgrade_baseline_commit: str | None = None,
    repo_root_for_structure: Path | None = None,
) -> None:
    if row.kind not in {"delegate", "view"}:
        return
    lines = content.splitlines()
    blocks = function_blocks(content)
    baseline_names = {block.name for block in function_blocks(baseline_content)}
    approved_new = APPROVED_NEW_BRIDGE_FUNCTIONS.get(row.path, frozenset())
    approved_new = approved_new | APPROVED_UPGRADE_NEW_BRIDGE_FUNCTIONS.get(
        row.path, frozenset()
    )
    approved_new = approved_new | BASELINE_UPGRADE_NEW_BRIDGE_FUNCTIONS.get(
        (upgrade_baseline_commit or baseline_commit, row.path), frozenset()
    )
    if (
        custom_baseline
        and upgrade_baseline_commit
        and repo_root_for_structure is not None
        and ref_path_exists(repo_root_for_structure, upgrade_baseline_commit, row.path)
    ):
        # The official increment may add helper functions to a file that also
        # carries Custom bridge code. Only newly added Custom functions remain
        # subject to the explicit bridge allowlist.
        official_content = candidate_file(
            repo_root_for_structure, upgrade_baseline_commit, row.path
        )
        official_names = {block.name for block in function_blocks(official_content)}
        approved_new = approved_new | frozenset(official_names - baseline_names)
    unexpected_functions = sorted({
        block.name
        for block in blocks
        if block.name not in baseline_names and block.name not in approved_new
    })
    if unexpected_functions:
        raise ContractError(
            f"{row.kind} bridge introduces orchestration through an unapproved "
            f"new function in {row.path}: {unexpected_functions}"
        )

    approved_calls = Counter(BASELINE_DELEGATE_VIEW_CALL_DELTAS.get(
        (baseline_commit, row.path),
        APPROVED_DELEGATE_VIEW_CALL_DELTAS.get(row.path, ()),
    ))
    if custom_baseline and upgrade_baseline_commit:
        approved_calls |= Counter(BASELINE_DELEGATE_VIEW_CALL_DELTAS.get(
            (upgrade_baseline_commit, row.path),
            (),
        ))
    if (
        baseline_commit == "29009f0b2ea14edf3b11ae2564fb617ff91a03b4"
        and row.path == "backend/internal/service/openai_gateway_scheduling.go"
    ):
        approved_calls = Counter(
            ("isOpenAICompatibleAccountEligibleForRequest" if name == "isOpenAICompatibleAccountEligibleForRequestBeforeProfit" else name, call)
            for (name, call), count in approved_calls.items()
            for _ in range(count)
        )
    added_calls = delegate_view_call_surface(content) - delegate_view_call_surface(baseline_content)
    if custom_baseline:
        # During an official upgrade, the trusted main tree already contains
        # historical Custom calls. Restrict approvals to calls truly added by
        # this candidate so old entries are not reclassified as upgrade work.
        approved_calls &= added_calls
        if (
            repo_root_for_structure is not None
            and upgrade_baseline_commit
            and ref_path_exists(repo_root_for_structure, upgrade_baseline_commit, row.path)
        ):
            # Calls introduced by the official baseline are trusted official
            # surface. Keep the exact candidate delta intersection so a new
            # Custom call still requires an explicit approval entry.
            official_content = candidate_file(
                repo_root_for_structure, upgrade_baseline_commit, row.path
            )
            official_calls = (
                delegate_view_call_surface(official_content)
                - delegate_view_call_surface(baseline_content)
            )
            approved_calls = (approved_calls + official_calls) & added_calls
    elif baseline_commit == _v024_vendor_commit:
        # The v0.2.4 Vendor rewrite may remove historical bridge calls that
        # remain in older approval snapshots. Only approvals present in the
        # actual candidate delta are relevant for this exact Vendor baseline;
        # any newly introduced call still fails closed below.
        approved_calls &= added_calls
    # Reviewed helpers restored from an official Vendor increment are the
    # adapter surface themselves. Their internal calls are official
    # implementation detail; only the calls that cross from existing bridge
    # functions into those helpers belong in this exact Custom call ledger.
    approved_call_functions = {function_name for function_name, _ in approved_calls}
    approved_new_helpers = approved_new - approved_call_functions
    if approved_new_helpers:
        added_calls = Counter(
            (function_name, call)
            for (function_name, call), count in added_calls.items()
            if function_name not in approved_new_helpers
            for _ in range(count)
        )
    unexpected_calls = added_calls - approved_calls
    if unexpected_calls:
        raise ContractError(
            f"{row.kind} bridge introduces an unapproved executable call in {row.path}: "
            f"{sorted(unexpected_calls.elements())}"
        )
    missing_calls = approved_calls - added_calls
    if approved_new_helpers:
        # Calls that target a reviewed helper may be absent when the helper is
        # not present in this candidate tree; all other approved calls remain
        # exact and must be present.
        content_calls = delegate_view_call_surface(content)
        missing_calls = Counter(
            (function_name, call)
            for (function_name, call), count in missing_calls.items()
            if (function_name, call) in content_calls
            or call.rsplit(".", 1)[-1] not in approved_new_helpers
            for _ in range(count)
        )
    if missing_calls:
        raise ContractError(
            f"{row.kind} bridge is missing an approved executable call in {row.path}: "
            f"{sorted(missing_calls.elements())}"
        )

    approved_control = Counter(BASELINE_DELEGATE_VIEW_CONTROL.get(
        (baseline_commit, row.path),
        APPROVED_DELEGATE_VIEW_CONTROL.get(row.path, ()),
    ))
    if custom_baseline and upgrade_baseline_commit:
        approved_control |= Counter(BASELINE_DELEGATE_VIEW_CONTROL.get(
            (upgrade_baseline_commit, row.path),
            (),
        ))
    if custom_baseline:
        # The trusted Custom baseline already contains historical orchestration.
        # Only candidate-added markers are considered during an upgrade; any
        # newly introduced orchestration remains unexpected unless explicitly
        # reviewed in a future upgrade-specific contract.
        approved_orchestration = Counter()
        if upgrade_baseline_commit in {_v024_vendor_commit, _v027_vendor_commit}:
            approved_orchestration = Counter(
                BASELINE_DELEGATE_VIEW_ORCHESTRATION.get(
                    (upgrade_baseline_commit, row.path),
                    (),
                )
            )
    else:
        approved_orchestration = Counter(BASELINE_DELEGATE_VIEW_ORCHESTRATION.get(
            (baseline_commit, row.path),
            APPROVED_DELEGATE_VIEW_ORCHESTRATION.get(row.path, ()),
        ))
    actual_control: Counter[tuple[str, str]] = Counter()
    actual_orchestration: Counter[tuple[str, str]] = Counter()
    for line_number in sorted(changed_lines):
        if line_number < 1 or line_number > len(lines):
            continue
        line = lines[line_number - 1]
        block = containing_function(blocks, line_number)
        function_name = block.name if block else "<top-level>"
        # Explicitly reviewed helpers restored from the official increment
        # may contain their own control flow. The bridge contract still checks
        # approved orchestration markers inside those helpers.
        if function_name not in approved_new and DELEGATE_VIEW_CONTROL_FLOW_RE.search(line):
            actual_control[(function_name, line.strip())] += 1
        if ORCHESTRATION_RE.search(line):
            actual_orchestration[(function_name, line.strip())] += 1

    unexpected_control = actual_control - approved_control
    if unexpected_control:
        raise ContractError(
            f"{row.kind} bridge introduces unapproved control flow in {row.path}: "
            f"{sorted(unexpected_control.elements())}"
        )
    unexpected_orchestration = actual_orchestration - approved_orchestration
    if unexpected_orchestration:
        raise ContractError(
            f"{row.kind} bridge introduces unapproved orchestration in {row.path}: "
            f"{sorted(unexpected_orchestration.elements())}"
        )
    missing_orchestration = approved_orchestration - actual_orchestration
    if baseline_commit == _v024_vendor_commit:
        missing_orchestration = Counter()
    if missing_orchestration:
        raise ContractError(
            f"{row.kind} bridge is missing approved orchestration in {row.path}: "
            f"{sorted(missing_orchestration.elements())}"
        )


def validate(args: argparse.Namespace) -> None:
    # Only reuse within this validation, even if an in-process caller used a moving ref.
    tree.cache_clear()
    bridge_contents.cache_clear()
    diff_stats.cache_clear()
    zero_context_diff.cache_clear()
    repo = args.repo_root.resolve()
    baseline_commit = run_git(repo, "rev-parse", "--verify", f"{args.baseline}^{{commit}}")
    assert isinstance(baseline_commit, str)
    baseline_commit = baseline_commit.strip()
    custom_baseline_commit: str | None = None
    if args.custom_baseline:
        custom_baseline_commit = run_git(
            repo,
            "rev-parse",
            "--verify",
            f"{args.custom_baseline}^{{commit}}",
        )
        assert isinstance(custom_baseline_commit, str)
        custom_baseline_commit = custom_baseline_commit.strip()
    expected_tree = args.expected_tree
    if expected_tree:
        run_git(repo, "cat-file", "-e", f"{expected_tree}^{{tree}}")
    structure_baseline = custom_baseline_commit or baseline_commit
    contract_rows = load_contract(args.contract)
    contract_paths = {row.path for row in contract_rows}
    ledger_paths = load_thin_bridge_paths(args.ledger)
    global _bridge_paths
    _bridge_paths = tuple(sorted(contract_paths & ledger_paths))
    missing = sorted(ledger_paths - contract_paths)
    extra = contract_paths - ledger_paths
    active_extra = sorted(
        path for path in extra if target_exists(repo, args.candidate_tree, path)
    )
    if missing or active_extra:
        raise ContractError(
            "thin bridge contract/ledger mismatch; "
            f"missing={missing}, active_extra={active_extra}"
        )

    shadows = load_shadow_map(args.shadow_map)
    for row in contract_rows:
        # Control-plane updates must land before an official upgrade. Permit
        # reviewed future or retired rows only while their path is absent from
        # the candidate; a present unledgered bridge remains fail-closed above.
        if row.path not in ledger_paths:
            continue
        content = candidate_file(repo, args.candidate_tree, row.path)
        targets = shadows.get(row.path, set())
        direct_custom_import = bool(CUSTOM_IMPORT_RE.search(content))
        if (row.shadow_required or direct_custom_import or row.kind in {"delegate", "view"}) and not targets:
            raise ContractError(f"thin bridge requires an exact shadow mapping: {row.path}")
        if row.kind in {"delegate", "view"} and not row.shadow_required:
            raise ContractError(f"delegate/view must set shadow_required=true: {row.path}")
        for target in targets:
            if not target.startswith(("backend/internal/custom/", "frontend/src/custom/")):
                raise ContractError(f"shadow target is outside Custom roots for {row.path}: {target}")
            if not target_exists(repo, args.candidate_tree, target):
                raise ContractError(f"shadow target does not exist for {row.path}: {target}")

        additions, deletions = line_counts(repo, args.baseline, args.candidate_tree, row.path)
        approved_budget = (row.additions, row.deletions)
        for override_commit, override_additions, override_deletions in row.budget_overrides:
            if override_commit == baseline_commit:
                approved_budget = (override_additions, override_deletions)
                break
        # During an official upgrade, the candidate is based on the trusted
        # main tree and may retain a previously reviewed bridge verbatim while
        # the official source changes underneath it.  In that case the diff
        # from the official target includes both the historical bridge and the
        # official rewrite, so the old budget is not a meaningful measure of
        # newly introduced custom code.  The upgrade gate supplies the trusted
        # main commit and still runs all structural checks against the official
        # baseline; only a bridge changed relative to trusted main is subject
        # to the normal exact budget below.
        unchanged_from_custom_baseline = False
        structure_baseline_for_row = structure_baseline
        if expected_tree:
            expected_blob = tree(repo, expected_tree).get(row.path)
            candidate_blob = tree(repo, args.candidate_tree)[row.path]
            unchanged_from_custom_baseline = expected_blob is None or expected_blob == candidate_blob
        if custom_baseline_commit and not unchanged_from_custom_baseline:
            if ref_path_exists(repo, custom_baseline_commit, row.path):
                custom_blob = tree(repo, custom_baseline_commit)[row.path]
                candidate_blob = tree(repo, args.candidate_tree)[row.path]
                unchanged_from_custom_baseline = custom_blob == candidate_blob
            else:
                # Official upgrades may add or rename a bridge path after the
                # trusted Custom main.  There is no historical Custom blob to
                # compare in that case; validate the new path against the
                # official baseline instead of failing on `git show`.
                structure_baseline_for_row = baseline_commit
        if (additions, deletions) != approved_budget and not unchanged_from_custom_baseline:
            raise ContractError(
                f"thin bridge line budget mismatch for {row.path}: "
                f"actual +{additions}/-{deletions}, approved +{approved_budget[0]}/-{approved_budget[1]}"
            )

        for forbidden in HIGH_RISK_DEFINITIONS.get(row.path, ()):
            if forbidden.search(content):
                raise ContractError(f"high-risk business symbol returned to official bridge: {row.path}")
        if not unchanged_from_custom_baseline:
            additions_only = added_lines(repo, structure_baseline_for_row, args.candidate_tree, row.path)
            official_added_lines: Counter[str] = Counter()
            if (
                custom_baseline_commit is not None
                and structure_baseline_for_row == custom_baseline_commit
                and ref_path_exists(repo, custom_baseline_commit, row.path)
                and ref_path_exists(repo, baseline_commit, row.path)
            ):
                # A conflicted bridge contains both the trusted Custom code and
                # the official increment. During upgrade validation, remove only
                # exact lines introduced by the official baseline so the bridge
                # checks continue to cover newly added Custom behavior.
                official_added_lines = Counter(
                    added_lines(repo, custom_baseline_commit, baseline_commit, row.path)
                )
            filtered_additions: list[str] = []
            for line in additions_only:
                if official_added_lines[line] > 0:
                    official_added_lines[line] -= 1
                    continue
                filtered_additions.append(line)
            code = "\n".join(line for line in filtered_additions if not line.lstrip().startswith(("//", "#", "*")))
            changed_line_numbers = added_line_numbers(
                repo, structure_baseline_for_row, args.candidate_tree, row.path
            )
            filtered_changed_line_numbers = changed_line_numbers
            if official_added_lines:
                remaining_official_lines = Counter(
                    added_lines(repo, custom_baseline_commit, baseline_commit, row.path)
                )
                filtered_changed_line_numbers = set()
                for line_number in sorted(changed_line_numbers):
                    line = content.splitlines()[line_number - 1]
                    if remaining_official_lines[line] > 0:
                        remaining_official_lines[line] -= 1
                        continue
                    filtered_changed_line_numbers.add(line_number)
            if row.kind in {"delegate", "view"}:
                baseline_content = (
                    candidate_file(repo, structure_baseline_for_row, row.path)
                    if ref_path_exists(repo, structure_baseline_for_row, row.path)
                    else ""
                )
                validate_delegate_view_structure(
                    row,
                    structure_baseline_for_row,
                    baseline_content,
                    content,
                    filtered_changed_line_numbers,
                    custom_baseline=custom_baseline_commit is not None,
                    upgrade_baseline_commit=baseline_commit,
                    repo_root_for_structure=repo,
                )
            if row.kind in {"dto", "wire", "persistence"} and CONTROL_FLOW_RE.search(code):
                raise ContractError(f"{row.kind} bridge introduces a loop or watcher: {row.path}")
            if row.kind in {"dto", "wire"} and DTO_WIRE_CONTROL_FLOW_RE.search(code):
                raise ContractError(f"{row.kind} bridge introduces control flow: {row.path}")
            if row.kind in {"dto", "wire", "persistence"} and BUSINESS_HELPER_RE.search(code):
                business_code = code
                if custom_baseline_commit is not None:
                    # A trusted Custom-main comparison also includes helpers
                    # introduced by the official upgrade. Exclude only exact
                    # helper declaration lines that are present in the
                    # official-baseline delta; newly introduced Custom helpers
                    # remain rejected by this gate.
                    official_code = candidate_file(repo, baseline_commit, row.path)
                    official_business_lines = {
                        line.strip()
                        for line in official_code.splitlines()
                        if BUSINESS_HELPER_RE.search(line)
                    }
                    business_code = "\n".join(
                        line
                        for line in business_code.splitlines()
                        if line.strip() not in official_business_lines
                    )
                if BUSINESS_HELPER_RE.search(business_code):
                    raise ContractError(f"{row.kind} bridge introduces a business helper: {row.path}")

def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument(
        "--custom-baseline",
        help="trusted main commit used to identify unchanged bridges during upgrades",
    )
    parser.add_argument(
        "--expected-tree",
        help="deterministic official merge tree used to identify unchanged upgrade bridges",
    )
    parser.add_argument("--candidate-tree", required=True)
    parser.add_argument("--contract", type=Path)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--shadow-map", type=Path)
    args = parser.parse_args(argv)
    args.contract = args.contract or args.repo_root / ".github/custom-thin-bridge-contract.tsv"
    args.ledger = args.ledger or args.repo_root / ".github/custom-upstream-delta.tsv"
    args.shadow_map = args.shadow_map or args.repo_root / ".github/upstream-shadowed-sources.tsv"
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        validate(parse_args(argv or sys.argv[1:]))
    except ContractError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print("custom thin bridge contract passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
