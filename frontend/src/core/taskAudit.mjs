export function secretDeadline(seconds, now = Date.now(), limit = 300) {
  const value = Number(seconds)
  return Number.isFinite(value) && value > 0 ? now + Math.min(value, limit) * 1000 : 0
}

export function remainingSeconds(deadline, now = Date.now()) {
  return deadline > now ? Math.ceil((deadline - now) / 1000) : 0
}

export function accountAuditItems(account) {
  if (!account) return [{ label: '入库记录', value: '本任务尚未关联账号记录' }]
  const credentials = account.credentials || {}
  const complete = credentials.oauth_access_token && credentials.refresh_token && credentials.id_token
  const password = account.password_set === '0' ? '未设置（免密）'
    : account.password_set === '1' && account.password_recorded ? '已设置，凭据受保护' : '未留存可用密码'
  return [
    { label: '入库记录', value: `账号 #${account.id}${account.asset_id ? ` · 资产 #${account.asset_id}` : ' · 未形成交付资产'}` },
    { label: '登录密码', value: password },
    { label: '网页凭据', value: `AT ${credentials.access_token ? '已保存' : '未取得'} · ST ${credentials.session_token ? '已保存' : '未取得'}` },
    { label: 'OAuth 凭据', value: `AT ${credentials.oauth_access_token ? '已保存' : '未取得'} · RT ${credentials.refresh_token ? '已保存' : '未取得'} · ID ${credentials.id_token ? '已保存' : '未取得'}` },
    { label: '授权状态', value: account.oauth_status === 'completed' ? (complete ? '已完成' : '记录与凭据不一致') : ({pending:'待补授权',running:'处理中',failed:'未完成'})[account.oauth_status] || '未确认' },
    { label: '手机验证', value: ({done:'已确认',pending:'待验证',submitted:'已提交待确认',none:'未确认',not_required:'本次无需',failed:'未通过'})[account.sms_verified] || '未确认' },
  ]
}

export function configurationAuditItems(audit = {}) {
  const snapshot = audit.snapshot || {}, batch = audit.batch || {}
  const known = value => value === null || value === undefined ? '未记录' : value
  return [
    { label: '配置来源', value: ({recorded:'任务创建时快照',missing:'本任务未留存快照',unreadable:'快照无法读取'})[snapshot.state] || '未记录' },
    { label: '任务目标', value: ({register:'仅注册',authorize:'注册并授权',deliver:'形成交付资产'})[batch.goal] || '未记录' },
    { label: '执行方式', value: batch.id ? `${({serial:'串行',parallel:'并发',pipeline:'流水线'})[batch.mode] || '未知'} · 并发 ${known(batch.concurrency)}` : '未记录' },
    { label: '启动间隔', value: batch.id ? `${known(batch.start_interval)} 秒` : '未记录' },
    { label: '尝试次数', value: `${known(audit.attempt_count)} / ${known(audit.max_attempts)}` },
    { label: '邮件等待', value: snapshot.email_timeout ? `${snapshot.email_timeout} 秒` : '未记录' },
    { label: '连接配置', value: ({direct:'直连',static:'静态代理',dynamic:'动态提取'})[snapshot.proxy_mode] || '未记录' },
    { label: '配置来源主机', value: snapshot.proxy_source_host || (snapshot.proxy_mode === 'direct' ? '不使用代理' : '未记录') },
    { label: '实际出口 IP', value: '未记录' },
    { label: '姓名 / 年龄', value: '未留存' },
  ]
}
