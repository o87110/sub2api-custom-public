import { describe, expect, it } from 'vitest'

import zhCommon from '@/i18n/locales/zh/common'

const codeSentViews = import.meta.glob(
  [
    '../../../views/auth/EmailVerifyView.vue',
    '../../../components/auth/PendingOAuthCreateAccountForm.vue'
  ],
  { query: '?raw', import: 'default', eager: true }
) as Record<string, string>

describe('auth.codeSentSuccess', () => {
  it('guides users to the inbox or spam folder in Simplified Chinese', () => {
    expect(zhCommon.auth.codeSentSuccess).toBe('验证码已发送！请查收您的收件箱或垃圾箱。')
  })

  it('is rendered by the registration and OAuth account creation views', () => {
    const sources = Object.values(codeSentViews)
    expect(sources).toHaveLength(2)
    for (const source of sources) {
      expect(source).toContain("t('auth.codeSentSuccess')")
    }
  })
})
