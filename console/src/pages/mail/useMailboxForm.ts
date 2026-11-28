import { ref, type Ref } from 'vue'
import { message } from 'ant-design-vue'
import { mailApi, settingsApi } from '@/api/client'
import type { useMailStore } from '@/stores/mail'
import { scopeToWire, type useSettingsStore } from '@/stores/settings'

export function useMailboxForm(store: ReturnType<typeof useMailStore>, settings: ReturnType<typeof useSettingsStore>, busy: Ref<boolean>) {
  const mailNote = ref('')
  const mailTesting = ref(false)
  const mailbox = ref({
    host: '', port: '993', ssl: true, user: '', pass: '',
    smtpHost: '', smtpPort: '465', smtpFrom: '',
  })
  const channel = ref<'' | 'oss' | 'imap'>('')

  function fillForms(): void {
    const scope = settings.mailScopes.wechat
    if (scope) {
      mailbox.value.host = scope.host || ''
      mailbox.value.port = scope.port ? String(scope.port) : '993'
      mailbox.value.ssl = scope.ssl
      mailbox.value.user = scope.user || ''
      mailbox.value.smtpHost = scope['smtp-host'] || ''
      mailbox.value.smtpPort = scope['smtp-port'] ? String(scope['smtp-port']) : '465'
      mailbox.value.smtpFrom = scope['smtp-from'] || ''
    }
    try {
      // 旧版本的 qtrade.ossbox 仅为浏览器草稿，不作为服务器生效配置。
      const selected = localStorage.getItem('qtrade.transport')
      if (selected === 'oss' || selected === 'imap') channel.value = selected
    } catch { /* 浏览器存储不可用不影响服务器配置 */ }
  }

  function rememberTransport(transport: 'oss' | 'imap'): void {
    channel.value = transport
    try { localStorage.setItem('qtrade.transport', transport) } catch { /* 仅记住页面选择 */ }
  }

  async function saveMailbox(): Promise<boolean> {
    if (!mailbox.value.host.trim() || !mailbox.value.user.trim()) {
      mailNote.value = '先填写收信服务器和邮件账号'
      message.warning(mailNote.value)
      return false
    }
    busy.value = true
    mailNote.value = ''
    try {
      const scope = settings.mailScopes.wechat
      scope.override = true
      scope.enabled = true
      scope.proto = 'imap'
      scope.host = mailbox.value.host.trim()
      scope.port = Number(mailbox.value.port) || 993
      scope.ssl = mailbox.value.ssl
      scope.user = mailbox.value.user.trim()
      scope.pass = mailbox.value.pass
      scope['smtp-host'] = mailbox.value.smtpHost.trim()
      scope['smtp-port'] = Number(mailbox.value.smtpPort) || 465
      scope['smtp-from'] = mailbox.value.smtpFrom.trim() || mailbox.value.user.trim()
      scope['template-id'] = 'ibquote-163-v1'
      await settingsApi.put('mail', {
        enabled: true,
        require_signature: settings.requireSignature,
        template_version: settings.mailTemplateVersion,
        scopes: { wechat: scopeToWire(scope) },
      })
      mailbox.value.pass = ''
      rememberTransport('imap')
      mailNote.value = '邮件中转已保存。密码只进凭据库，页面不再显示。'
      message.success('邮件账号已保存')
      await store.reloadAll()
      return true
    } catch (e) {
      mailNote.value = e instanceof Error ? e.message : '保存失败'
      message.error(mailNote.value)
      return false
    } finally {
      busy.value = false
    }
  }

  async function testMailbox(): Promise<void> {
    if (!await saveMailbox()) return
    mailTesting.value = true
    try {
      const result = await mailApi.test('inbound')
      const imap = result.imap_ok ? 'IMAP 已连通' : 'IMAP 未连通'
      const pop3 = result.pop3_ok ? 'POP3 已连通' : 'POP3 未连通'
      mailNote.value = `${imap}，${pop3}。这一步只登录邮件账号，不会发信。`
      message.success('邮件账号测试完成')
    } catch (e) {
      mailNote.value = e instanceof Error ? e.message : '测试失败'
      message.error(mailNote.value)
    } finally {
      mailTesting.value = false
    }
  }
  return { mailNote, mailTesting, mailbox, channel, fillForms, rememberTransport, saveMailbox, testMailbox }
}
