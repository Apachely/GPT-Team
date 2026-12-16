import { Plus } from '@element-plus/icons-vue'
import { request, post, type Row } from './api'
import { text, textarea, select, toggle, number, type Field, type FormSpec } from './forms'
import { col, type Resource } from './resources'
import { announcementTargeting, announcementTargetSummary } from './announcementTargeting.mjs'
import { announcementTemplates } from './announcementPresentation.mjs'

const audiences = { user: '兑换页', agent: '客户工作台', all: '兑换页与客户工作台' }
const displayModes: Record<string, string> = { scroll: '逐条轮播', modal: '弹窗公告', both: '轮播与弹窗' }
export function announcementResource(url: string, distributor = false): Resource {
  const edit = async (row?: Row): Promise<FormSpec> => {
    const owned = distributor || Boolean(row?.owner_agent_id)
    const options = await request(`${url}/options${!distributor && row?.owner_agent_id ? `?owner_agent_id=${Number(row.owner_agent_id)}` : ''}`)
    const fields: Field[] = [{ ...text('title', '标题', true), wide: true }, { ...textarea('markdown', '公告正文 (Markdown)', true), wide: true, rows: 7 },
      ...(!distributor ? [select('audience', '展示位置', audiences, 'all')] : []),
      select('template', '公告模板', announcementTemplates, 'notice'),
      select('display_mode', '兑换页展示形式', displayModes, 'both'),
      { ...select('target_scope', '接收范围', { all: owned ? '公开展示' : '全部可见用户', selected: '指定客户类型、等级或用户' }, 'all'), wide: true, help: owned ? '公开展示：在专属兑换页公开展示，并展示给关联客户。指定范围：仅向符合条件的已登录客户展示。' : '客户类型、等级与指定用户满足任一条件即可接收；匿名访客不会看到指定范围的公告。' },
      { key: 'target_customer_types', label: '客户类型（可多选）', type: 'select', multiple: true, default: [], wide: true, visible: v => v.target_scope === 'selected', options: (options.customer_types || []).map((item: Row) => ({ label: item.label, value: item.value })), help: owned ? '仅包含与您关联的客户。' : '已授权分销按当前授权状态接收；授权取消后不再属于该类型。' },
      { key: 'target_level_ranks', label: '会员等级（可多选）', type: 'select', multiple: true, default: [], wide: true, visible: v => v.target_scope === 'selected', options: (options.levels || []).map((level: Row) => ({ label: String(level.name || `L${level.rank}`).replaceAll('代理', '会员'), value: level.rank })) },
      { key: 'target_account_ids', label: '指定用户（可搜索并多选）', type: 'select', multiple: true, default: [], wide: true, visible: v => v.target_scope === 'selected', options: (options.accounts || []).map((account: Row) => ({ label: `${account.display_name || account.username || `用户 #${account.id}`} · ${account.email || account.username || account.id}`, value: account.id })), help: '客户类型、等级与指定用户满足任一条件即可接收。未选择任何对象时无人可见。' },
      toggle('enabled', '发布'), number('sort_order', '排序', 0, -1000000, 1000000), { key: 'starts_at', label: '开始时间', type: 'datetime' }, { key: 'ends_at', label: '结束时间', type: 'datetime' },
    ]
    return { title: row ? '编辑公告' : '新增公告', fields, values: row || {}, summary: values => owned && values.target_scope !== 'selected' ? '在专属兑换页公开展示，并展示给关联客户' : announcementTargetSummary(values), submit: values => post(row ? `${url}/${row.id}` : url, {
      title: values.title, markdown: values.markdown, audience: distributor ? 'all' : values.audience,
      display_mode: values.display_mode || 'scroll',
      template: values.template || 'notice',
      enabled: Boolean(values.enabled), sort_order: values.sort_order || 0, starts_at: values.starts_at || null, ends_at: values.ends_at || null, ...announcementTargeting(values),
    }, { method: row ? 'PUT' : 'POST' }) }
  }
  return { key: 'announcements', title: distributor ? '客户公告' : '公告', url, rows: d => d.items || d.announcements || [],
    columns: [col('title', '标题', undefined, 220), { key: 'display_mode', label: '展示形式', format: (row: Row) => displayModes[row.display_mode || 'scroll'] }, ...(!distributor ? [{ key: 'owner_agent_id', label: '发布来源', minWidth: 175, format: (row: Row) => row.owner_agent_id ? `${row.owner_display_name || '客户'} · ${row.owner_agent_no || `#${row.owner_agent_id}`}` : '平台公告' }] : []), { key: 'target_scope', label: '接收范围', minWidth: 280, format: (row: Row) => row.target_scope !== 'selected' && (distributor || row.owner_agent_id) ? '公开展示' : announcementTargetSummary(row) }, ...(!distributor ? [{ key: 'audience', label: '展示位置', format: (row: Row) => audiences[row.audience as keyof typeof audiences] || row.audience }] : []), col('enabled', '已发布', 'boolean'), col('sort_order', '排序'), col('starts_at', '开始时间', 'time', 175), col('ends_at', '结束时间', 'time', 175)],
    actions: [{ label: '新增公告', icon: Plus, form: () => edit() }],
    rowActions: [{ label: '编辑', form: row => edit(row) }, { label: '切换发布', run: row => { announcementTargeting({ ...row, enabled: !row.enabled }); return post(`${url}/${row.id}/enabled`, { enabled: !row.enabled }) } }, { label: '删除', danger: true, confirm: '确定删除此公告？', run: row => post(`${url}/${row.id}`, {}, { method: 'DELETE' }) }],
  }
}
