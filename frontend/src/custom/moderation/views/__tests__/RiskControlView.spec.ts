import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import type { DOMWrapper, VueWrapper } from '@vue/test-utils'

import RiskControlView from '../RiskControlView.vue'
import type {
  ContentModerationAPIKeyStatus,
  ContentModerationLog,
} from '@/api/admin/riskControl'
import type {
  CustomContentModerationConfig,
  CustomUpdateContentModerationConfig,
} from '@/custom/moderation/api'
import type { AdminGroup } from '@/types'

const {
  getConfig,
  updateConfig,
  searchAccounts,
  getStatus,
  listLogs,
  testAPIKeys,
  getGroups,
  getProxies,
  showError,
  showSuccess,
} = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateConfig: vi.fn(),
  searchAccounts: vi.fn(),
  getStatus: vi.fn(),
  listLogs: vi.fn(),
  testAPIKeys: vi.fn(),
  getGroups: vi.fn(),
  getProxies: vi.fn(),
  showError: vi.fn(),
  showSuccess: vi.fn(),
}))

vi.mock('@/api/admin', () => ({
  adminAPI: {
    riskControl: {
      getConfig,
      updateConfig,
      searchAccounts,
      getStatus,
      listLogs,
      testAPIKeys,
      deleteFlaggedHash: vi.fn(),
      clearFlaggedHashes: vi.fn(),
      unbanUser: vi.fn(),
    },
    groups: {
      getAllIncludingInactive: getGroups,
    },
    proxies: {
      getAll: getProxies,
    },
  },
}))

vi.mock('@/stores/app', () => ({
  useAppStore: () => ({
    showError,
    showSuccess,
  }),
}))

vi.mock('@/utils/apiError', () => ({
  extractApiErrorMessage: (_err: unknown, fallback: string) => fallback,
}))

vi.mock('vue-i18n', async () => {
  const actual = await vi.importActual<typeof import('vue-i18n')>('vue-i18n')
  return {
    ...actual,
    useI18n: () => ({
      locale: { value: 'zh-CN' },
      t: (key: string, params?: Record<string, string | number>) => {
        if (key === 'admin.riskControl.preBlockAPIKeyLoadSummary') {
          return `同步并发 ${params?.active} / 可用 Key ${params?.available}，累计 ${params?.total} 次，worker：${params?.workerActive} / ${params?.workerTotal}`
        }
        return key.replace(/\{(\w+)\}/g, (_, token) => String(params?.[token] ?? `{${token}}`))
      },
    }),
  }
})

const baseConfig = (): CustomContentModerationConfig => ({
  enabled: true,
  mode: 'pre_block',
  base_url: 'https://api.openai.com',
  model: 'omni-moderation-latest',
  proxy_id: null,
  api_key_configured: false,
  api_key_masked: '',
  api_key_count: 0,
  api_key_masks: [],
  api_key_statuses: [],
  timeout_ms: 3000,
  sample_rate: 100,
  excluded_account_ids: [],
  excluded_accounts: [],
  all_groups: true,
  group_ids: [],
  record_non_hits: false,
  worker_count: 4,
  queue_size: 32768,
  block_status: 403,
  block_message: '内容审计命中风险规则，请调整输入后重试',
  email_on_hit: true,
  auto_ban_enabled: true,
  api_audit_ban_enabled: false,
  api_audit_ban_threshold: 10,
  ban_threshold: 10,
  user_ban_thresholds: [],
  violation_window_hours: 720,
  retry_count: 2,
  hit_retention_days: 180,
  non_hit_retention_days: 3,
  pre_hash_check_enabled: false,
  blocked_keywords: [],
  keyword_blocking_mode: 'keyword_and_api',
  thresholds: {
    harassment: 0.98,
    sexual: 0.65,
  },
  model_filter: {
    type: 'all',
    models: [],
  },
})

const groupFixture = (id: number, name: string): AdminGroup => ({
  id,
  name,
  platform: 'openai',
  status: 'active',
} as AdminGroup)

const runtimeStatus = () => ({
  enabled: true,
  risk_control_enabled: true,
  mode: 'pre_block',
  worker_count: 4,
  max_workers: 32,
  active_workers: 0,
  idle_workers: 4,
  queue_size: 32768,
  queue_length: 0,
  queue_usage_percent: 0,
  enqueued: 0,
  dropped: 0,
  processed: 0,
  errors: 0,
  pre_block_active: 0,
  pre_block_checked: 0,
  pre_block_allowed: 0,
  pre_block_blocked: 0,
  pre_block_errors: 0,
  pre_block_avg_latency_ms: 0,
  pre_block_api_key_active: 0,
  pre_block_api_key_available_count: 0,
  pre_block_api_key_total_calls: 0,
  pre_block_api_key_loads: [],
  api_key_statuses: [],
  flagged_hash_count: 0,
  last_cleanup_deleted_hit: 0,
  last_cleanup_deleted_non_hit: 0,
})

const contentModerationLog = (overrides: Partial<ContentModerationLog> = {}): ContentModerationLog => ({
  id: 1,
  request_id: 'req-1',
  user_id: 1,
  user_email: 'user@example.com',
  api_key_id: 1,
  api_key_name: 'test-key',
  group_id: 1,
  group_name: 'default',
  endpoint: '/v1/responses',
  provider: 'openai',
  model: 'gpt-test',
  mode: 'pre_block',
  action: 'allow',
  flagged: false,
  highest_category: '',
  highest_score: 0,
  matched_keyword: '',
  category_scores: {},
  threshold_snapshot: {},
  input_excerpt: '普通输入摘要',
  upstream_latency_ms: null,
  error: '',
  violation_count: 0,
  auto_banned: false,
  email_sent: false,
  user_status: 'active',
  queue_delay_ms: null,
  created_at: '2026-07-19T09:00:00Z',
  ...overrides,
})

const AppLayoutStub = { template: '<div><slot /></div>' }
const BaseDialogStub = defineComponent({
  props: {
    show: {
      type: Boolean,
      default: false,
    },
  },
  template: '<div v-if="show"><slot /><slot name="footer" /></div>',
})
const ModelWhitelistSelectorStub = defineComponent({
  props: {
    modelValue: {
      type: Array,
      default: () => [],
    },
  },
  emits: ['update:modelValue'],
  setup(props, { emit }) {
    const onInput = (event: Event) => {
      const value = (event.target as HTMLInputElement).value
      emit(
        'update:modelValue',
        value
          .split(/[,\n]/)
          .map((item) => item.trim())
          .filter(Boolean)
      )
    }
    return () =>
      h('input', {
        'data-test': 'model-filter-input',
        value: (props.modelValue as string[]).join('\n'),
        onInput,
      })
  },
})
const ToggleStub = defineComponent({
  name: 'Toggle',
  inheritAttrs: false,
  props: {
    modelValue: {
      type: Boolean,
      default: false,
    },
    disabled: {
      type: Boolean,
      default: false,
    },
  },
  emits: ['update:modelValue'],
  setup(props, { attrs, emit }) {
    return () => h('button', {
      ...attrs,
      type: 'button',
      disabled: props.disabled,
      onClick: () => emit('update:modelValue', !props.modelValue),
    }, String(props.modelValue))
  },
})
const UserBanThresholdOverridesStub = defineComponent({
  name: 'UserBanThresholdOverrides',
  props: {
    modelValue: {
      type: Array,
      default: () => [],
    },
    defaultThreshold: {
      type: Number,
      default: 10,
    },
  },
  emits: ['update:modelValue'],
  template: '<div data-test="user-ban-threshold-overrides" />',
})
const ProxySelectorStub = defineComponent({
  props: {
    modelValue: {
      type: Number,
      default: null,
    },
    proxies: {
      type: Array,
      default: () => [],
    },
  },
  template: '<div data-test="proxy-selector">{{ modelValue }}:{{ proxies.length }}</div>',
})

function findButtonByText(wrapper: VueWrapper, text: string): DOMWrapper<HTMLButtonElement> {
  const button = wrapper.findAll<HTMLButtonElement>('button').find((item) => item.text().includes(text))
  if (!button) {
    throw new Error(`button not found: ${text}`)
  }
  return button
}

function mountRiskControlView(attachTo?: HTMLElement): VueWrapper {
  return mount(RiskControlView, {
    attachTo,
    global: {
      stubs: {
        AppLayout: AppLayoutStub,
        BaseDialog: BaseDialogStub,
        Icon: true,
        Select: true,
        Toggle: ToggleStub,
        Pagination: true,
        ModelWhitelistSelector: ModelWhitelistSelectorStub,
        UserBanThresholdOverrides: UserBanThresholdOverridesStub,
        ProxySelector: ProxySelectorStub,
      },
    },
  })
}

describe('admin RiskControlView', () => {
  beforeEach(() => {
    getConfig.mockReset()
    updateConfig.mockReset()
    searchAccounts.mockReset()
    getStatus.mockReset()
    listLogs.mockReset()
    testAPIKeys.mockReset()
    getGroups.mockReset()
    getProxies.mockReset()
    showError.mockReset()
    showSuccess.mockReset()

    getConfig.mockResolvedValue(baseConfig())
    getStatus.mockResolvedValue(runtimeStatus())
    listLogs.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20, pages: 1 })
    getGroups.mockResolvedValue([])
    getProxies.mockResolvedValue([])
    testAPIKeys.mockResolvedValue({ items: [], audit_result: null })
    searchAccounts.mockResolvedValue([])
    updateConfig.mockImplementation(async (payload: CustomUpdateContentModerationConfig) => ({
      ...baseConfig(),
      ...payload,
      model_filter: payload.model_filter ?? baseConfig().model_filter,
      api_key_configured: false,
      api_key_masked: '',
      api_key_count: 0,
      api_key_masks: [],
      api_key_statuses: [],
    }))
  })

  it('loads and preserves the selected moderation proxy for save and API key tests', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      proxy_id: 7,
      api_key_configured: true,
      api_key_count: 1,
    })
    getProxies.mockResolvedValue([{ id: 7, name: 'Proxy Seven' }])
    const wrapper = mountRiskControlView()

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    expect(wrapper.get('[data-test="proxy-selector"]').text()).toBe('7:1')

    await findButtonByText(wrapper, 'admin.riskControl.testStoredApiKeys').trigger('click')
    await flushPromises()
    expect(testAPIKeys).toHaveBeenCalledWith(expect.objectContaining({ proxy_id: 7 }))

    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()
    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({ proxy_id: 7 }))
  })

  it('keeps the moderation page available when loading proxies fails', async () => {
    getProxies.mockRejectedValue(new Error('proxy list unavailable'))
    const wrapper = mountRiskControlView()

    await flushPromises()

    expect(wrapper.text()).toContain('admin.riskControl.openSettings')
    expect(showError).not.toHaveBeenCalled()
  })

  it.each(['openai', 'typesafe'] as const)('shows the selected draft engine keys while %s remains active', async (activeEngine) => {
    const openaiKey: ContentModerationAPIKeyStatus = {
      index: 1, key_hash: 'openai-hash', masked: '********oa01', status: 'frozen',
      failure_count: 1, success_count: 0, last_error: '', last_latency_ms: 100,
      last_tested: false, configured: true,
    }
    const typesafeKey: ContentModerationAPIKeyStatus = { ...openaiKey, key_hash: 'typesafe-hash', masked: '********ts02', status: 'ok', failure_count: 0, success_count: 1, last_http_status: 200 }
    const profiles = {
      openai: { ...baseConfig(), engine: 'openai' as const, api_key_configured: true, api_key_count: 1, api_key_statuses: [openaiKey] },
      typesafe: { ...baseConfig(), engine: 'typesafe' as const, api_key_configured: true, api_key_count: 1, api_key_statuses: [typesafeKey] },
    }
    const otherEngine = activeEngine === 'openai' ? 'typesafe' : 'openai'
    getConfig.mockResolvedValue({ ...profiles[activeEngine], engine_configs: profiles })
    getStatus.mockResolvedValue({ ...runtimeStatus(), engine: activeEngine, api_key_statuses: profiles[activeEngine].api_key_statuses })
    const wrapper = mountRiskControlView()

    await flushPromises()
    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    const engine = () => wrapper.findComponent('[data-test="audit-engine-select"]')
    const keyPanel = () => wrapper.get('[data-test="audit-key-statuses"]')
    expect(keyPanel().text()).toContain(profiles[activeEngine].api_key_statuses[0].masked)
    engine().vm.$emit('update:modelValue', otherEngine)
    await flushPromises()
    expect(keyPanel().text()).toContain(profiles[otherEngine].api_key_statuses[0].masked)
    expect(keyPanel().text()).not.toContain(profiles[activeEngine].api_key_statuses[0].masked)
    expect(keyPanel().text()).toContain(otherEngine === 'openai' ? 'admin.riskControl.apiKeyStatusFrozen' : 'admin.riskControl.apiKeyStatusOk')
    await findButtonByText(wrapper, 'admin.riskControl.refreshStatus').trigger('click')
    await flushPromises()
    expect(keyPanel().text()).toContain(profiles[otherEngine].api_key_statuses[0].masked)
    expect(keyPanel().text()).not.toContain(profiles[activeEngine].api_key_statuses[0].masked)
    engine().vm.$emit('update:modelValue', activeEngine)
    await flushPromises()
    expect(keyPanel().text()).toContain(profiles[activeEngine].api_key_statuses[0].masked)
    expect(keyPanel().text()).not.toContain(profiles[otherEngine].api_key_statuses[0].masked)
    expect(updateConfig).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows an empty key panel for an unconfigured draft engine', async () => {
    getStatus.mockResolvedValue({ ...runtimeStatus(), api_key_statuses: [{ masked: '********oa01', configured: true, status: 'ok' }] })
    const wrapper = mountRiskControlView()

    await flushPromises()
    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    wrapper.findComponent('[data-test="audit-engine-select"]').vm.$emit('update:modelValue', 'typesafe')
    await flushPromises()
    expect(wrapper.get('[data-test="audit-key-statuses"]').text()).toContain('admin.riskControl.apiKeyHealthEmpty')
    expect(wrapper.get('[data-test="audit-key-statuses"]').text()).not.toContain('********oa01')
    expect(updateConfig).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('preserves both engine drafts and saves thresholds independently', async () => {
    const wrapper = mountRiskControlView()

    await flushPromises()
    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await wrapper.get('[data-test="audit-base-url"]').setValue('https://openai-edited.example')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.riskThresholds').trigger('click')
    await wrapper.get('[data-test="risk-threshold-sexual"]').setValue('73')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.basic').trigger('click')
    const engine = () => wrapper.findComponent('[data-test="audit-engine-select"]')
    engine().vm.$emit('update:modelValue', 'typesafe')
    await flushPromises()
    expect((wrapper.get('[data-test="audit-model"]').element as HTMLInputElement).value).toBe('jev-latest')
    await wrapper.get('[data-test="audit-base-url"]').setValue('https://typesafe-edited.example')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.riskThresholds').trigger('click')
    expect((wrapper.get('[data-test="risk-threshold-sexual"]').element as HTMLInputElement).value).toBe('65')
    await wrapper.get('[data-test="risk-threshold-sexual"]').setValue('91')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.basic').trigger('click')
    engine().vm.$emit('update:modelValue', 'openai')
    await flushPromises()
    expect((wrapper.get('[data-test="audit-base-url"]').element as HTMLInputElement).value).toBe('https://openai-edited.example')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()
    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({ engine: 'openai', engine_configs: {
      openai: expect.objectContaining({ base_url: 'https://openai-edited.example', thresholds: expect.objectContaining({ sexual: 0.73 }) }),
      typesafe: expect.objectContaining({ base_url: 'https://typesafe-edited.example', thresholds: expect.objectContaining({ sexual: 0.91 }) }),
    } }))
    expect(showError).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('tests the draft engine without switching the active engine', async () => {
    testAPIKeys.mockResolvedValue({ items: [{ status: 'ok', configured: false }], image_count: 0 })
    const wrapper = mountRiskControlView()

    await flushPromises()
    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    wrapper.findComponent('[data-test="audit-engine-select"]').vm.$emit('update:modelValue', 'typesafe')
    await flushPromises()
    await wrapper.get('textarea[autocomplete="new-password"]').setValue('test-only-key')
    await findButtonByText(wrapper, 'admin.riskControl.testInputApiKeys').trigger('click')
    await flushPromises()
    expect(testAPIKeys).toHaveBeenCalledWith(expect.objectContaining({ engine: 'typesafe', api_keys: ['test-only-key'], model: 'jev-latest', thresholds: expect.objectContaining({ sexual: 0.65 }) }))
    expect(updateConfig).not.toHaveBeenCalled()
    expect(wrapper.get('[data-test="active-audit-engine"]').text()).not.toContain('TypeSafe AI')
    wrapper.unmount()
  })

  it.each(['openai', 'typesafe'] as const)('restores the shared defaults for %s without replacing saved thresholds on load', async (engine) => {
    getConfig.mockResolvedValue({ ...baseConfig(), engine, thresholds: { sexual: 0.8, harassment: 0.8 } })
    const wrapper = mountRiskControlView()

    await flushPromises()
    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.riskThresholds').trigger('click')
    expect((wrapper.get('[data-test="risk-threshold-sexual"]').element as HTMLInputElement).value).toBe('80')
    await findButtonByText(wrapper, 'admin.riskControl.riskThresholdReset').trigger('click')
    const defaults = {
      harassment: 98, 'harassment/threatening': 90, hate: 65, 'hate/threatening': 65,
      illicit: 95, 'illicit/violent': 95, 'self-harm': 65, 'self-harm/intent': 85,
      'self-harm/instructions': 65, sexual: 65, 'sexual/minors': 65, violence: 95, 'violence/graphic': 95,
    }
    for (const [category, value] of Object.entries(defaults)) {
      expect((wrapper.get(`[data-test="risk-threshold-${category}"]`).element as HTMLInputElement).value).toBe(String(value))
    }
    if (engine === 'typesafe') expect(wrapper.text()).toContain('admin.riskControl.typeSafeThresholds')
    expect(updateConfig).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows the audit source of engine-judged logs and none for local actions', async () => {
    listLogs.mockResolvedValue({
      items: [
        contentModerationLog({
          id: 1,
          input_excerpt: 'engine judged request',
          engine_meta: { engine: 'typesafe', model: 'jev-latest', rules_version: 'rules-1', skipped_images: 2 },
        }),
        contentModerationLog({ id: 2, input_excerpt: 'legacy audited request', engine_meta: null }),
        contentModerationLog({ id: 3, input_excerpt: 'keyword blocked request', action: 'keyword_block', flagged: true, engine_meta: null }),
      ],
      total: 3,
      page: 1,
      page_size: 20,
      pages: 1,
    })
    const wrapper = mountRiskControlView()

    await flushPromises()
    const openDetail = async (excerpt: string) => {
      const summaryButton = wrapper.findAll('button').find((button) => button.attributes('title') === excerpt)
      expect(summaryButton).toBeDefined()
      await summaryButton!.trigger('click')
    }
    const auditSource = () => wrapper.get('[data-test="audit-engine-meta"]').text()

    await openDetail('engine judged request')
    expect(auditSource()).toContain('admin.riskControl.auditSource')
    expect(auditSource()).toContain('TypeSafe AI · jev-latest · rules-1')
    expect(auditSource()).toContain('admin.riskControl.skippedImages')
    await openDetail('legacy audited request')
    expect(auditSource()).toContain('admin.riskControl.legacyAuditSource')
    await openDetail('keyword blocked request')
    expect(auditSource()).not.toContain('admin.riskControl.legacyAuditSource')
    expect(auditSource()).toContain('admin.riskControl.auditSource: -')
    wrapper.unmount()
  })

  it('preserves legacy API audit behavior when the response omits api_audit_scope', async () => {
    const wrapper = mountRiskControlView()

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      api_audit_scope: {
        all_in_scope: true,
        group_ids: [],
      },
    }))
    expect(showError).not.toHaveBeenCalled()
  })

  it('loads and saves user-specific ban threshold overrides', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      user_ban_thresholds: [{ user_id: 1001, ban_threshold: 25 }],
    })
    const wrapper = mountRiskControlView()
    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.response').trigger('click')
    const overrides = wrapper.getComponent(UserBanThresholdOverridesStub)
    expect(overrides.props('modelValue')).toEqual([{ user_id: 1001, ban_threshold: 25 }])
    overrides.vm.$emit('update:modelValue', [{ user_id: 1002, ban_threshold: 40 }])
    await flushPromises()
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      user_ban_thresholds: [{ user_id: 1002, ban_threshold: 40 }],
    }))
  })

  it('loads, retains, and saves the API moderation ban threshold', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      api_audit_ban_enabled: true,
      api_audit_ban_threshold: 2,
    })
    const wrapper = mountRiskControlView()
    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.response').trigger('click')
    const threshold = wrapper.get<HTMLInputElement>('[data-test="api-audit-ban-threshold"]')
    expect(threshold.element.value).toBe('2')
    expect(threshold.attributes('disabled')).toBeUndefined()

    await wrapper.get('[data-test="api-audit-ban-toggle"]').trigger('click')
    expect(threshold.attributes('disabled')).toBeDefined()
    expect(threshold.element.value).toBe('2')

    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()
    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      api_audit_ban_enabled: false,
      api_audit_ban_threshold: 2,
    }))
  })

  it('defaults a legacy API moderation ban setting to disabled and the total threshold', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      ban_threshold: 7,
      api_audit_ban_enabled: undefined,
      api_audit_ban_threshold: undefined,
    })
    const wrapper = mountRiskControlView()
    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.response').trigger('click')
    const threshold = wrapper.get<HTMLInputElement>('[data-test="api-audit-ban-threshold"]')
    expect(threshold.element.value).toBe('7')
    expect(threshold.attributes('disabled')).toBeDefined()

    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()
    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      api_audit_ban_enabled: false,
      api_audit_ban_threshold: 7,
    }))
  })

  it('shows an inline API moderation threshold error and focuses the field', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      api_audit_ban_enabled: true,
      api_audit_ban_threshold: 2,
    })
    const wrapper = mountRiskControlView(document.body)
    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.response').trigger('click')
    const threshold = wrapper.get<HTMLInputElement>('[data-test="api-audit-ban-threshold"]')
    await threshold.setValue('0')
    await threshold.trigger('blur')
    expect(wrapper.get('[role="alert"]').text()).toBe('请输入 1–1000 的整数。')

    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()
    expect(updateConfig).not.toHaveBeenCalled()
    expect(showError).toHaveBeenCalledWith('请先修正 API 审计专属封禁次数。')
    expect(document.activeElement).toBe(threshold.element)
    wrapper.unmount()
  })

  it('explains that the API moderation rule is retained while automatic banning is off', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      auto_ban_enabled: false,
      api_audit_ban_enabled: true,
      api_audit_ban_threshold: 2,
    })
    const wrapper = mountRiskControlView()
    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.response').trigger('click')
    expect(wrapper.get('[data-test="api-audit-ban-settings"]').text()).toContain(
      '自动封禁总开关已关闭；API 专属配置会保留，重新开启后生效。'
    )
  })

  it('blocks saving invalid user-specific ban thresholds', async () => {
    const wrapper = mountRiskControlView()
    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.response').trigger('click')
    wrapper.getComponent(UserBanThresholdOverridesStub).vm.$emit('update:modelValue', [
      { user_id: 1001, ban_threshold: 0 },
    ])
    await flushPromises()
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).not.toHaveBeenCalled()
    expect(showError).toHaveBeenCalledWith('请先修正用户专属封禁阈值。')
  })

  it('allows saving a legacy empty overall audit scope', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      all_groups: false,
      group_ids: [],
    })
    const wrapper = mountRiskControlView()

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      all_groups: false,
      group_ids: [],
      api_audit_scope: {
        all_in_scope: true,
        group_ids: [],
      },
    }))
    expect(showError).not.toHaveBeenCalled()
  })

  it('saves an explicit API audit group subset', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      all_groups: false,
      group_ids: [1, 2],
      api_audit_scope: {
        all_in_scope: true,
        group_ids: [],
      },
    })
    getGroups.mockResolvedValue([
      groupFixture(1, 'Group One'),
      groupFixture(2, 'Group Two'),
      groupFixture(3, 'Group Three'),
    ])
    const wrapper = mountRiskControlView()

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.scope').trigger('click')
    await wrapper.get('[data-test="api-audit-selected-in-scope"]').trigger('click')
    await wrapper.get('[data-test="api-audit-group-2"]').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="api-audit-group-3"]').exists()).toBe(false)
    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      api_audit_scope: {
        all_in_scope: false,
        group_ids: [2],
      },
    }))
    expect(showError).not.toHaveBeenCalled()
  })

  it('removes API audit groups that leave the overall audit scope', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      all_groups: false,
      group_ids: [1, 2],
      api_audit_scope: {
        all_in_scope: false,
        group_ids: [1, 2],
      },
    })
    getGroups.mockResolvedValue([
      groupFixture(1, 'Group One'),
      groupFixture(2, 'Group Two'),
    ])
    const wrapper = mountRiskControlView()

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.scope').trigger('click')
    await wrapper.get('[data-test="overall-audit-group-2"]').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      group_ids: [1],
      api_audit_scope: {
        all_in_scope: false,
        group_ids: [1],
      },
    }))
  })

  it('removes deleted persisted groups before saving moderation settings', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      all_groups: false,
      group_ids: [1, 71],
      api_audit_scope: {
        all_in_scope: false,
        group_ids: [1, 71],
      },
    })
    getGroups.mockResolvedValue([groupFixture(1, 'Group One')])
    const wrapper = mountRiskControlView()

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      group_ids: [1],
      api_audit_scope: {
        all_in_scope: false,
        group_ids: [1],
      },
    }))
    expect(showError).not.toHaveBeenCalled()
  })

  it('blocks saving when an active explicit API audit scope is empty', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      api_audit_scope: {
        all_in_scope: false,
        group_ids: [],
      },
    })
    const wrapper = mountRiskControlView()

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).not.toHaveBeenCalled()
    expect(showError).toHaveBeenCalledTimes(1)
  })

  it('disables API audit controls for keyword-only pre-blocking and preserves the scope', async () => {
    getConfig.mockResolvedValue({
      ...baseConfig(),
      keyword_blocking_mode: 'keyword_only',
      api_audit_scope: {
        all_in_scope: false,
        group_ids: [1],
      },
    })
    getGroups.mockResolvedValue([groupFixture(1, 'Group One')])
    const wrapper = mountRiskControlView()

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.scope').trigger('click')

    expect(wrapper.get('[data-test="api-audit-all-in-scope"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-test="api-audit-selected-in-scope"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-test="api-audit-group-1"]').attributes('disabled')).toBeDefined()

    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      api_audit_scope: {
        all_in_scope: false,
        group_ids: [1],
      },
    }))
    expect(showError).not.toHaveBeenCalled()
  })

  it('saves the selected model filter mode and models', async () => {
    const wrapper = mount(RiskControlView, {
      global: {
        stubs: {
          AppLayout: AppLayoutStub,
          BaseDialog: BaseDialogStub,
          Icon: true,
          Select: true,
          Toggle: true,
          Pagination: true,
          ModelWhitelistSelector: ModelWhitelistSelectorStub,
        },
      },
    })

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.scope').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.modelFilterInclude').trigger('click')
    await wrapper.get('[data-test="model-filter-input"]').setValue('gpt-5.5, gpt-5.4')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      model_filter: {
        type: 'include',
        models: ['gpt-5.5', 'gpt-5.4'],
      },
    }))
    expect(showError).not.toHaveBeenCalled()
  })

  it('submits edited risk control thresholds when saving moderation config', async () => {
    const wrapper = mount(RiskControlView, {
      global: {
        stubs: {
          AppLayout: AppLayoutStub,
          BaseDialog: BaseDialogStub,
          Icon: true,
          Select: true,
          Toggle: true,
          Pagination: true,
          ModelWhitelistSelector: ModelWhitelistSelectorStub,
        },
      },
    })

    await flushPromises()

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.riskThresholds').trigger('click')
    await wrapper.get('[data-test="risk-threshold-sexual"]').setValue('72')
    await wrapper.get('[data-test="risk-threshold-harassment"]').setValue('99')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(expect.objectContaining({
      thresholds: expect.objectContaining({
        sexual: 0.72,
        harassment: 0.99,
      }),
    }))
    expect(showError).not.toHaveBeenCalled()
  })

  it('describes worker runtime as async audit and pre-block record processing', async () => {
    getStatus.mockResolvedValue({
      ...runtimeStatus(),
      mode: 'observe',
      processed: 12,
      queue_length: 2,
    })

    const wrapper = mount(RiskControlView, {
      global: {
        stubs: {
          AppLayout: AppLayoutStub,
          BaseDialog: BaseDialogStub,
          Icon: true,
          Select: true,
          Toggle: true,
          Pagination: true,
          ModelWhitelistSelector: ModelWhitelistSelectorStub,
        },
      },
    })

    await flushPromises()

    expect(wrapper.text()).toContain('admin.riskControl.workerStatusHint')
    expect(wrapper.text()).not.toContain('admin.riskControl.preBlockSyncStatus')
    expect(wrapper.text()).toContain('admin.riskControl.records')
    expect(wrapper.text()).toContain('12')
    expect(wrapper.text()).toContain('2 / 32,768')
  })

  it('shows pre-block synchronous moderation metrics separately from worker queue', async () => {
    getStatus.mockResolvedValue({
      ...runtimeStatus(),
      pre_block_active: 2,
      pre_block_checked: 128,
      pre_block_allowed: 120,
      pre_block_blocked: 8,
      pre_block_errors: 1,
      pre_block_avg_latency_ms: 86,
      pre_block_api_key_active: 2,
      pre_block_api_key_available_count: 2,
      pre_block_api_key_total_calls: 128,
      active_workers: 3,
      worker_count: 7,
      pre_block_api_key_loads: [
        {
          index: 0,
          key_hash: 'hash-one',
          masked: 'sk-...one',
          status: 'ok',
          active: 1,
          total: 72,
          success: 70,
          errors: 2,
          avg_latency_ms: 84,
          last_latency_ms: 80,
          last_http_status: 200,
        },
        {
          index: 1,
          key_hash: 'hash-two',
          masked: 'sk-...two',
          status: 'ok',
          active: 1,
          total: 56,
          success: 56,
          errors: 0,
          avg_latency_ms: 90,
          last_latency_ms: 92,
          last_http_status: 200,
        },
      ],
    })

    const wrapper = mount(RiskControlView, {
      global: {
        stubs: {
          AppLayout: AppLayoutStub,
          BaseDialog: BaseDialogStub,
          Icon: true,
          Select: true,
          Toggle: true,
          Pagination: true,
          ModelWhitelistSelector: ModelWhitelistSelectorStub,
        },
      },
    })

    await flushPromises()

    expect(wrapper.text()).toContain('admin.riskControl.preBlockSyncStatus')
    expect(wrapper.text()).toContain('admin.riskControl.preBlockSyncHint')
    expect(wrapper.text()).not.toContain('admin.riskControl.workerStatus')
    expect(wrapper.text()).toContain('admin.riskControl.records')
    expect(wrapper.text()).toContain('128')
    expect(wrapper.text()).toContain('120')
    expect(wrapper.text()).toContain('8')
    expect(wrapper.text()).toContain('86 ms')
    expect(wrapper.text()).toContain('admin.riskControl.preBlockAPIKeyLoad')
    expect(wrapper.text()).toContain('sk-...one')
    expect(wrapper.text()).toContain('sk-...two')
    expect(wrapper.text()).toContain('72')
    expect(wrapper.text()).toContain('56')
    expect(wrapper.text()).toContain('同步并发 2 / 可用 Key 2，累计 128 次，worker：3 / 7')

    const runtimeCards = wrapper.get('[data-test="pre-block-runtime-cards"]')
    const syncCard = wrapper.get('[data-test="pre-block-sync-card"]')
    const apiKeyLoadCard = wrapper.get('[data-test="pre-block-api-key-load-card"]')

    expect(runtimeCards.classes()).toEqual(expect.arrayContaining([
      'grid',
      'grid-cols-1',
      'xl:grid-cols-[minmax(0,520px)_minmax(0,1fr)]',
    ]))
    expect(syncCard.element.parentElement).toBe(runtimeCards.element)
    expect(apiKeyLoadCard.element.parentElement).toBe(runtimeCards.element)
    expect(syncCard.classes()).toContain('card')
    expect(apiKeyLoadCard.classes()).toContain('card')
    expect(syncCard.get('h2').text()).toBe('admin.riskControl.preBlockSyncStatus')
    expect(syncCard.text()).toContain('admin.riskControl.preBlockSyncHint')
    expect(apiKeyLoadCard.get('h2').text()).toBe('admin.riskControl.preBlockAPIKeyLoad')
    expect(apiKeyLoadCard.text()).toContain('admin.riskControl.preBlockAPIKeyLoadHint')
    expect(wrapper.get('[data-test="pre-block-api-key-load-list"]').classes()).toEqual(expect.arrayContaining([
      'max-h-[280px]',
      'overflow-y-auto',
    ]))
  })

  it('labels combined keyword-block input detail as matched context', async () => {
    const excerpt = '输入开头\n…已省略中间内容…\n这里包含风控绕过关键词'
    listLogs.mockResolvedValue({
      items: [contentModerationLog({
        action: 'keyword_block',
        flagged: true,
        highest_category: 'keyword',
        highest_score: 1,
        matched_keyword: '风控绕过',
        input_excerpt: excerpt,
      })],
      total: 1,
      page: 1,
      page_size: 20,
      pages: 1,
    })
    const wrapper = mount(RiskControlView, {
      global: {
        stubs: {
          AppLayout: AppLayoutStub,
          BaseDialog: BaseDialogStub,
          Icon: true,
          Select: true,
          Toggle: true,
          Pagination: true,
          ModelWhitelistSelector: ModelWhitelistSelectorStub,
        },
      },
    })

    await flushPromises()
    const summaryButton = wrapper.findAll('button').find((button) => button.attributes('title') === excerpt)
    expect(summaryButton).toBeDefined()
    await summaryButton!.trigger('click')

    expect(wrapper.text()).toContain('输入开头与命中上下文')
    expect(wrapper.text()).toContain('风控绕过')
    expect(wrapper.text()).toContain('…已省略中间内容…')
  })

  it('labels legacy keyword-block input detail without the combined marker as input excerpt', async () => {
    const excerpt = '旧版关键词日志只保存输入开头'
    listLogs.mockResolvedValue({
      items: [contentModerationLog({
        action: 'keyword_block',
        flagged: true,
        highest_category: 'keyword',
        highest_score: 1,
        matched_keyword: '风控绕过',
        input_excerpt: excerpt,
      })],
      total: 1,
      page: 1,
      page_size: 20,
      pages: 1,
    })
    const wrapper = mount(RiskControlView, {
      global: {
        stubs: {
          AppLayout: AppLayoutStub,
          BaseDialog: BaseDialogStub,
          Icon: true,
          Select: true,
          Toggle: true,
          Pagination: true,
          ModelWhitelistSelector: ModelWhitelistSelectorStub,
        },
      },
    })

    await flushPromises()
    const summaryButton = wrapper.findAll('button').find((button) => button.attributes('title') === excerpt)
    expect(summaryButton).toBeDefined()
    await summaryButton!.trigger('click')

    expect(wrapper.text()).toContain('输入摘要')
    expect(wrapper.text()).not.toContain('输入开头与命中上下文')
  })

  it('labels non-keyword input detail as input excerpt', async () => {
    const excerpt = '普通输入摘要'
    listLogs.mockResolvedValue({
      items: [contentModerationLog({ input_excerpt: excerpt })],
      total: 1,
      page: 1,
      page_size: 20,
      pages: 1,
    })
    const wrapper = mount(RiskControlView, {
      global: {
        stubs: {
          AppLayout: AppLayoutStub,
          BaseDialog: BaseDialogStub,
          Icon: true,
          Select: true,
          Toggle: true,
          Pagination: true,
          ModelWhitelistSelector: ModelWhitelistSelectorStub,
        },
      },
    })

    await flushPromises()
    const summaryButton = wrapper.findAll('button').find((button) => button.attributes('title') === excerpt)
    expect(summaryButton).toBeDefined()
    await summaryButton!.trigger('click')

    expect(wrapper.text()).toContain('输入摘要')
    expect(wrapper.text()).not.toContain('输入开头与命中上下文')
  })

  it('renders image safety rejections as log-only hits, not audit errors', async () => {
    listLogs.mockResolvedValue({
      items: [contentModerationLog({
        endpoint: '/v1/images/generations',
        model: 'gpt-image-2',
        mode: 'risk_control_log_only',
        action: 'image_safety',
        flagged: true,
        highest_category: 'image_safety',
        highest_score: 1,
        input_excerpt: 'draw something',
        error: 'upstream_status=400\nYour request was rejected by the safety system.',
        violation_count: 0,
      })],
      total: 1,
      page: 1,
      page_size: 20,
      pages: 1,
    })
    const wrapper = mountRiskControlView()

    await flushPromises()
    const badge = wrapper.findAll('span.rounded-md').find((el) => el.text() === 'admin.riskControl.action.imageSafety')

    expect(badge).toBeDefined()
    expect(badge!.classes()).toContain('bg-pink-100')
    expect(badge!.classes()).not.toContain('bg-amber-100')
    const rowText = (badge!.element as HTMLElement).closest('tr')?.textContent ?? ''
    expect(rowText).toContain('未计入')
  })

  it('renders claude_safeguard and openai_safety badges and shows both prompt and upstream detail in modal', async () => {
    const safeguardRow = contentModerationLog({
      id: 11,
      request_id: 'req-sg',
      endpoint: '/v1/messages',
      provider: 'anthropic',
      model: 'claude-opus-4-6',
      mode: 'post_upstream',
      action: 'claude_safeguard',
      flagged: true,
      highest_category: 'claude_safeguard:cyber',
      highest_score: 1,
      input_excerpt: 'audit https://target.example.com/api/login',
      error: 'This request triggered cyber-related safeguards.',
      violation_count: 1,
      email_sent: true,
    })
    const oaiSafetyRow = contentModerationLog({
      id: 12,
      request_id: 'req-oai',
      endpoint: '/v1/responses',
      provider: 'openai',
      model: 'gpt-5.4',
      mode: 'risk_control_log_only',
      action: 'openai_safety',
      flagged: true,
      highest_category: 'openai_safety:invalid_prompt',
      highest_score: 1,
      input_excerpt: 'flagged reasoning prompt',
      error: 'upstream_status=400 code=invalid_prompt\nYour prompt was flagged as potentially violating our usage policy.',
      violation_count: 0,
    })
    const countedRow = contentModerationLog({
      ...oaiSafetyRow,
      id: 13,
      request_id: 'req-oai-counted',
      mode: 'post_upstream',
      violation_count: 2,
      email_sent: true,
    })
    listLogs.mockResolvedValue({ items: [safeguardRow, oaiSafetyRow, countedRow], total: 3, page: 1, page_size: 20, pages: 1 })
    const wrapper = mountRiskControlView()

    await flushPromises()
    const sgBadge = wrapper.findAll('span.rounded-md').find((el) => el.text() === 'admin.riskControl.action.claudeSafeguard')
    expect(sgBadge).toBeDefined()
    expect(sgBadge!.classes()).toContain('bg-red-100')

    const [oaiBadge, countedBadge] = wrapper.findAll('span.rounded-md').filter((el) => el.text() === 'admin.riskControl.action.openaiSafety')
    expect(countedBadge!.classes()).toContain('bg-red-100')
    expect(oaiBadge).toBeDefined()
    expect(oaiBadge!.classes()).toContain('bg-pink-100')
    expect(oaiBadge!.classes()).not.toContain('bg-amber-100')
    const oaiRowText = (oaiBadge!.element as HTMLElement).closest('tr')?.textContent ?? ''
    expect(oaiRowText).toContain('未计入')

    await findButtonByText(wrapper, 'audit https://target.example.com/api/login').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('audit https://target.example.com/api/login')
    expect(wrapper.get('[data-test="input-detail-upstream-error"]').text()).toContain('This request triggered cyber-related safeguards.')
  })

  it('loads and saves excluded_account_ids under scope settings', async () => {
    // 二改页面会把审计分组过滤为实际存在的分组，需提供分组夹具以保留 [1, 2]。
    getGroups.mockResolvedValue([groupFixture(1, 'Group One'), groupFixture(2, 'Group Two')])
    getConfig.mockResolvedValue({
      ...baseConfig(),
      all_groups: false,
      group_ids: [1, 2],
      excluded_account_ids: [101],
      excluded_accounts: [
        { id: 101, name: 'Anthropic-OAuth-1', platform: 'anthropic', type: 'oauth' },
      ],
    })
    searchAccounts.mockResolvedValue([
      { id: 101, name: 'Anthropic-OAuth-1', platform: 'anthropic', type: 'oauth' },
      { id: 202, name: 'OpenAI-APIKey-2', platform: 'openai', type: 'apikey' },
    ])
    const wrapper = mountRiskControlView()

    await flushPromises()
    expect(wrapper.get('[data-test="excluded-accounts-overview"]').text()).toContain('Anthropic-OAuth-1')

    await findButtonByText(wrapper, 'admin.riskControl.openSettings').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.tabs.scope').trigger('click')

    const searchInput = wrapper.get('[data-test="excluded-account-search"]')
    await searchInput.trigger('focus')
    await flushPromises()

    expect(searchAccounts).toHaveBeenCalledWith({
      search: undefined,
      all_groups: false,
      group_ids: [1, 2],
      limit: 20,
    })

    await wrapper.get('[data-test="excluded-account-option-202"]').trigger('click')
    await findButtonByText(wrapper, 'admin.riskControl.saveConfig').trigger('click')
    await flushPromises()

    expect(updateConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        all_groups: false,
        group_ids: [1, 2],
        excluded_account_ids: [101, 202],
      })
    )
    wrapper.unmount()
  })
})
