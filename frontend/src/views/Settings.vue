<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Refresh, Connection, Message } from '@element-plus/icons-vue'
import { pageData, post, type Row } from '../core/api'
import { useListing } from '../core/listing'
import { useSession } from '../core/session'
import { text, textarea, number, optionalNumber, select, toggle, secret, inSection, type Field, type FormSpec } from '../core/forms'
import { invites, apiKeys, announcements, audit } from '../core/adminResources'
import ResourceView from './ResourceView.vue'
import FormDialog from '../components/FormDialog.vue'
import SettingsEditor from '../components/SettingsEditor.vue'
import { settingsSections } from '../core/navigation'

const route = useRoute()
const session = useSession()
const { data, loading, error, load } = useListing((_, signal) => pageData('/admin/settings', {}, signal))
const form = ref<FormSpec | null>(null)
const busy = ref(false)
const editor = ref<InstanceType<typeof SettingsEditor>>()
const tab = computed(() => route.query.tab === 'password' ? 'general' : String(route.query.tab || 'general'))
const title = computed(() => settingsSections.find(([key]) => key === tab.value)?.[1] || '基础设置')
const resources: Row = { 'api-keys': apiKeys, invites, announcements, audit }
const bool = (v: any) => v === true || ['true', '1', 'on'].includes(String(v))
const advanced = (field: Field): Field => ({ ...field, advanced: true })
const wide = (field: Field): Field => ({ ...field, wide: true })
const configuredSecret = (field: Field, configured: boolean) => ({ ...field, secretConfigured: configured })
const sectionDescriptions: Record<string, string> = {
  '站点品牌': '这些内容会出现在客户登录与兑换页面。',
  '交付与购卡': '选择平台支持的交付形式，并维护客户购买入口。',
  '客户注册': '管理邀请码注册与注册验证。',
  '席位分配': '设置新工作区容量，以及邀请成员前的剩余席位检查。',
  '质保与清退': '明确卡密的计时方式与到期成员的处理规则。',
  '充值设置': '设置会员在线充值的结算规则。',
  '后台定时任务': '低频维护项；展开后可调整刷新与同步周期。',
  '邮件发送': '用于注册验证、找回密码和其他系统邮件。',
  '库存通知': '库存低于设定数量时，向配置的地址发送提醒。',
  '上游网络连接': '配置当前服务器访问上游服务的网络出口。',
  '登录验证': '使用人机验证保护公开登录与注册入口。',
}
const groupDescriptions: Record<string, string> = {
  'seat-template': '只改变兑换页的展示布局。',
  'card-purchase': '留空时不展示对应的外部购卡入口。',
  'team-import': '用于后续导入工作区的默认容量。',
  'seat-safety': '预留余量会从可分配席位中扣除。',
  'warranty-auto-kick': '分别管理到期记录、非授权成员和后台邀请成员；更多规则可在高级选项中调整。',
  'epay-recharge-fee': '按到账积分计算，已创建订单保留创建时的手续费快照。',
  'smtp': '填写邮件服务商提供的服务器、端口与授权码。连接测试使用已经保存的配置。',
  'webhook': '密钥留空时保留现有值，需要删除时请使用高级选项。',
}
type SettingItem = {
  key: string; title: string; section: string; advanced?: boolean
  fields: Field[]; values: Row; endpoint?: string; submit?: (values: Row) => Promise<any>
}
const groups = computed(() => {
  const d = data.value
  const smtp = d.smtp_config || {}
  const payment = d.epay_merchant_config || {}
  const sectionItems: Record<string, SettingItem[]> = {
    general: [
      { key: 'site-identity', title: '站点信息', section: '站点品牌',
        fields: [text('site_name', '站点名称', true), { key: 'site_logo', label: '站点 Logo', type: 'image' }],
        values: { site_name: d.site_name, site_logo: d.site_logo } },
      { key: 'seat-template', title: '兑换页模板', section: '站点品牌',
        fields: [wide(select('template', '兑换页模板', { classic: '经典', focus: '聚焦' }, 'classic'))], values: { template: d.seat_template } },
      { key: 'maintenance', title: '维护模式', section: '前台维护',
        fields: [
          wide(toggle('enabled', '开启维护模式')),
          wide(text('title', '维护标题', true)),
          { ...textarea('message', '维护说明', true), wide: true, rows: 5 },
          text('eta', '预计恢复时间'), text('contact', '联系方式'),
        ],
        values: { enabled: bool(d.maintenance_enabled), title: d.maintenance_title,
          message: d.maintenance_message, eta: d.maintenance_eta, contact: d.maintenance_contact } },
      { key: 'delivery-mode', title: '交付模式', section: '交付与购卡',
        fields: [wide(select('mode', '交付模式', { invite: '邮箱邀请', json: 'JSON 账号', hybrid: '双模式' }, 'invite'))], values: { mode: d.delivery_mode } },
      { key: 'card-purchase', title: '购卡入口', section: '交付与购卡',
        fields: [text('redeem_card_purchase_url', '兑换页购卡地址'), text('agent_card_purchase_url', '客户充值购卡地址')],
        values: { redeem_card_purchase_url: d.redeem_card_purchase_url, agent_card_purchase_url: d.agent_card_purchase_url } },
    ],
    business: [
      { key: 'agent-registration', title: '注册开关', section: '客户注册',
        fields: [{ ...toggle('enabled', '开放客户注册'), help: '新客户注册需要有效邀请码。关闭后停止接受注册和发送注册验证码；已有客户仍可登录。' }],
        values: { enabled: bool(d.agent_registration_enabled) } },
      { key: 'epay', title: '在线支付', section: '充值设置',
        fields: [
          wide(toggle('enabled', '开放在线充值')),
          ...inSection('商户配置', [
            wide(text('gateway_url', '支付接口地址')),
            { ...wide(toggle('allow_http_gateway', '允许此通道使用 HTTP')),
              visible: values => /^http:\/\//i.test(String(values.gateway_url || '').trim()),
              help: 'HTTP 收银台未加密，存在拦截与篡改风险。开启后仅通过签名通知确认到账，不支持 HTTP 主动查单补账。' },
            text('pid', '商户 ID'),
            configuredSecret(secret('merchant_secret', '商户密钥'), bool(payment.key_configured)),
          ]),
          ...inSection('支付方式', [
            toggle('alipay_enabled', '支付宝'), toggle('wxpay_enabled', '微信支付'),
          ]),
          ...inSection('充值限额', [
            { ...optionalNumber('max_amount_points', '单笔充值上限 (积分)', Number(payment.min_amount_points ?? 1)),
              precision: 2, required: true,
              help: '按充值积分限制，手续费另计；保存后对新订单生效。' },
          ]),
        ],
        values: { ...payment, merchant_secret: '',
          max_amount_points: payment.max_amount_points == null ? undefined : Number(payment.max_amount_points) } },
      { key: 'epay-recharge-fee', title: '充值手续费', section: '充值设置',
        fields: [{ ...number('fee_percent', '手续费比例 (%)', 0, 0, 100), precision: 2, required: true,
          help: '会员支付时按到账积分计算，手续费以人民币收取，比例最高 100%。' }],
        values: { fee_percent: Number(d.epay_recharge_fee_percent || 0) } },
      { key: 'team-import', title: '工作区容量', section: '席位分配',
        fields: [number('default_team_max_members', '默认总席位', 6, 1, 100)], values: { default_team_max_members: Number(d.default_team_max_members) } },
      { key: 'redemption-queue', title: '兑换排队', section: '席位分配',
        fields: [number('concurrency', '同时处理的兑换数', 1, 1, 10)],
        values: { concurrency: Number(d.redemption_concurrency || 1) } },
      { key: 'seat-safety', title: '分配校验', section: '席位分配',
        fields: [toggle('enabled', '邀请前同步席位'), number('margin', '保留余量', 0, 0, 20)],
        values: { enabled: bool(d.invite_precheck_seats_enabled), margin: Number(d.seat_capacity_margin) } },
      { key: 'warranty', title: '质保计时', section: '质保与清退',
        fields: [wide(select('expiration_mode', '质保起算方式', { first_use: '首次兑换起算', refresh_on_redeem: '每次兑换刷新' }))],
        values: { expiration_mode: d.warranty_expiration_mode } },
      { key: 'warranty-auto-kick', title: '成员清退', section: '质保与清退',
        fields: [
          toggle('enabled', '到期自动清退'), number('usage_period_days', '普通码使用期 (天)', 30, 1, 3650),
          advanced(number('interval_minutes', '检查间隔 (分钟)', 1, 1, 1440)),
          advanced(wide(toggle('unauthorized_enabled', '清退无邮箱及未授权成员'))),
          advanced(wide(toggle('admin_invited_enabled', '清退启用后过期的后台邀请成员'))),
          advanced(number('admin_invited_period_days', '后台邀请使用期 (天)', 30, 1, 3650)),
        ], values: {
          enabled: bool(d.warranty_auto_kick_enabled), interval_minutes: Number(d.warranty_auto_kick_interval_minutes),
          usage_period_days: Number(d.auto_kick_usage_period_days), unauthorized_enabled: bool(d.auto_kick_unauthorized_enabled),
          admin_invited_enabled: bool(d.auto_kick_admin_invited_enabled), admin_invited_period_days: Number(d.auto_kick_admin_invited_period_days),
        } },
      { key: 'token-refresh', title: '凭据刷新', section: '后台定时任务', advanced: true,
        fields: [number('interval_minutes', '凭据刷新间隔 (分钟)', 30, 5, 1440), number('window_hours', '到期前刷新 (小时)', 2, 1, 24), text('client_id', 'Client ID')],
        values: { interval_minutes: Number(d.token_refresh_interval_minutes), window_hours: Number(d.token_refresh_window_hours), client_id: d.token_refresh_client_id } },
      { key: 'team-auto-refresh', title: '工作区同步', section: '后台定时任务', advanced: true,
        fields: [toggle('enabled', '定时同步工作区'), number('interval_hours', '同步检查间隔 (小时)', 12, 1, 168), number('refresh_interval_days', '同步周期 (天)', 7, 1, 30)],
        values: { enabled: bool(d.periodic_team_sync_enabled), interval_hours: Number(d.periodic_team_sync_interval_hours), refresh_interval_days: Number(d.periodic_team_sync_days) } },
    ],
    mail: [
      { key: 'smtp', title: '邮件服务', section: '邮件发送', fields: [
        text('smtp_host', 'SMTP 主机', true), number('smtp_port', '端口', 465, 1, 65535),
        text('smtp_username', '用户名'), configuredSecret(secret('smtp_password', '邮箱授权码'), bool(smtp.password_configured)),
        text('smtp_from_email', '发件邮箱', true), text('smtp_from_name', '发件名称'),
        select('transport', '连接加密', { tls: 'SSL / TLS', starttls: 'STARTTLS', none: '不加密', ...(bool(smtp.smtp_tls) && bool(smtp.smtp_starttls) ? { legacy: 'SSL / TLS + STARTTLS' } : {}) }),
        advanced(toggle('clear_password', '清除已保存授权码')),
        advanced(number('verification_code_ttl_seconds', '验证码有效期 (秒)', 300, 60, 3600)),
        advanced(number('verification_send_interval_seconds', '发送间隔 (秒)', 60, 1, 3600)),
        advanced(number('verification_daily_limit', '每日发送上限', 10, 1, 10000)),
        advanced(number('verification_max_attempts', '验证尝试上限', 5, 1, 100)),
      ], values: { ...smtp, transport: bool(smtp.smtp_tls) ? bool(smtp.smtp_starttls) ? 'legacy' : 'tls' : bool(smtp.smtp_starttls) ? 'starttls' : 'none' },
      submit: ({ transport, ...values }) => post('/admin/smtp/config', {
        ...values, smtp_tls: ['tls', 'legacy'].includes(transport), smtp_starttls: ['starttls', 'legacy'].includes(transport),
      }) },
      { key: 'webhook', title: '库存预警', section: '库存通知',
        fields: [text('webhook_url', 'Webhook 地址'), number('low_stock_threshold', '库存预警阈值', 10),
          advanced(configuredSecret(secret('api_key', 'Webhook API Key'), !!d.api_key)), advanced(toggle('_clear_key', '清除已保存 API Key'))],
        values: { webhook_url: d.webhook_url, low_stock_threshold: Number(d.low_stock_threshold) },
        submit: ({ _clear_key, api_key, ...v }) => post('/admin/settings/webhook', { ...v, ...(_clear_key ? { api_key: '' } : api_key ? { api_key } : {}) }) },
    ],
    advanced: [
      { key: 'proxy', title: '上游 API 网络代理', section: '上游网络连接',
        fields: [
          { ...toggle('enabled', '启用网络代理'), help: '服务器访问上游 API 的网络出口，用于成员同步、邀请、额度查询和凭据刷新；不是分销商设置，与注册浏览器的网络代理分开。' },
          { ...text('proxy', '网络代理地址'), placeholder: 'http://host:port', help: '支持 HTTP、HTTPS、SOCKS5 和 SOCKS5H。服务器可直接访问时保持关闭。' },
        ],
        values: { enabled: bool(d.proxy_enabled), proxy: d.proxy } },
      { key: 'turnstile', title: '人机验证', section: '登录验证',
        fields: [wide(toggle('enabled', '启用人机验证')), text('site_key', 'Site Key'), configuredSecret(secret('secret_key', 'Secret Key'), bool(d.turnstile_secret_configured)), advanced(toggle('clear_secret', '清除已保存 Secret Key'))],
        values: { enabled: bool(d.turnstile_enabled), site_key: d.turnstile_site_key } },
    ],
  }
  return (sectionItems[tab.value] || sectionItems.general!).map(item => ({
    ...item, description: groupDescriptions[item.key], sectionDescription: sectionDescriptions[item.section],
    submit: item.submit || ((values: Row) => post(item.endpoint || `/admin/settings/${item.key}`, values)),
  }))
})
async function refresh() {
  if (editor.value && !await editor.value.confirmDiscard()) return
  editor.value?.resetDrafts()
  await load()
}
async function settingsSaved() {
  if (!session.ready) return
  await load(true)
  await session.loadBrand().catch(() => {})
}
async function testConnection() {
  if (busy.value) return
  busy.value = true
  try {
    const response = await post('/admin/smtp/test-connection')
    ElMessage.success(response.message || 'SMTP 连接成功')
  } catch (e: any) { ElMessage.error(e.message) } finally { busy.value = false }
}
function testMail() {
  form.value = { title: '发送测试邮件', fields: [text('recipient', '收件邮箱', true)], submit: v => post('/admin/smtp/test', v) }
}
</script>
<template>
  <section class="business-page settings-page">
    <header class="page-header"><h1>{{ title }}</h1></header>
    <ResourceView v-if="resources[tab]" :key="tab" :resource="resources[tab]" />
    <div v-else class="settings-band" v-loading="loading">
      <el-alert v-if="error" :title="error" type="error" :closable="false" />
      <SettingsEditor v-if="Object.keys(data).length" :key="tab" ref="editor" :groups="groups" :disabled="loading || !!error" @saved="settingsSaved">
        <template #actions><el-tooltip content="刷新设置"><el-button :icon="Refresh" :disabled="loading || editor?.saving" aria-label="刷新设置" @click="refresh" /></el-tooltip></template>
        <template #section-smtp><div class="settings-section-actions">
          <el-tooltip :content="editor?.dirtyGroups.length ? '请先保存修改，再测试已保存的配置' : '检查已保存的服务器与授权码'">
            <span><el-button :icon="Connection" :loading="busy" :disabled="loading || editor?.saving || !!editor?.dirtyGroups.length" aria-label="测试 SMTP 连接" @click="testConnection">测试连接</el-button></span>
          </el-tooltip>
          <el-tooltip :content="editor?.dirtyGroups.length ? '请先保存修改，再发送测试邮件' : '向指定邮箱发送一封测试邮件'">
            <span><el-button :icon="Message" :disabled="loading || editor?.saving || !!editor?.dirtyGroups.length" aria-label="发送测试邮件" @click="testMail">发送测试邮件</el-button></span>
          </el-tooltip>
        </div></template>
      </SettingsEditor>
    </div>
    <FormDialog :spec="form" @close="form = null" @saved="settingsSaved" />
  </section>
</template>

<style scoped>
.settings-page :deep(.settings-index-actions) { margin-left: auto; }
.settings-band { background: transparent; padding: 0; }
.settings-section-actions { display: flex; flex-wrap: wrap; gap: 7px; }
.settings-section-actions .el-button { margin: 0; padding: 8px 10px; min-height: 32px; font-size: 12px; }
@media (max-width: 600px) {
  .settings-page-header { align-items: flex-start; gap: 16px; }
  .settings-page-header h1 { font-size: 23px; }
  .settings-page-header p { font-size: 12px; }
}
</style>
