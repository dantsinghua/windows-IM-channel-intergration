import { config } from '@vue/test-utils'

// Keep the previously inline WeChat section visible in shallow account page mounts.
// Explicit suite and per-mount stubs retain precedence.
const previous = config.global.stubs
config.global.stubs = {
  WechatWizardSteps: false,
  ...(Array.isArray(previous) ? Object.fromEntries(previous.map(name => [name, true])) : previous),
}
