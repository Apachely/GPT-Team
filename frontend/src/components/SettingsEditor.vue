<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate } from 'vue-router'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox, type FormInstance } from 'element-plus'
import { Check, RefreshLeft, ArrowDown } from '@element-plus/icons-vue'
import type { Field, FormSpec } from '../core/forms'
import type { Row } from '../core/api'
import SettingField from './SettingField.vue'
import { initialSettingsModel, settingsPayload } from '../core/settingsDraft.mjs'

type Group = FormSpec & { key: string; section: string; advanced?: boolean; description?: string; sectionDescription?: string }
type Draft = { model: Row; initial: string; error: string }
const props = defineProps<{ groups: Group[]; disabled?: boolean }>()
const route = useRoute()
const router = useRouter()
const emit = defineEmits<{ saved: [results: Row[]] }>()
const drafts = reactive<Record<string, Draft>>({})
const forms = new Map<string, FormInstance>()
const saving = ref(false)
const expanded = reactive<Record<string, boolean>>({})
const expandedSections = reactive<Record<string, boolean>>({})
const activeSection = ref('')
const sectionElements = new Map<string, HTMLElement>()
const sections = computed(() => [...new Set(props.groups.map(group => group.section))].map(title => ({
  title, groups: props.groups.filter(group => group.section === title),
  description: props.groups.find(group => group.section === title)?.sectionDescription,
  advanced: props.groups.filter(group => group.section === title).every(group => group.advanced),
})))
const visibleSections = computed(() => {
  const requested = String(route.query.section || '')
  const active = sections.value.some(section => section.title === requested) ? requested : sections.value[0]?.title
  return sections.value.filter(section => section.title === active)
})
const changed = (draft: Draft) => JSON.stringify(draft.model) !== draft.initial
const dirtyGroups = computed(() => props.groups.filter(group => drafts[group.key] && changed(drafts[group.key]!)))
function fieldSections(fields: Field[]) {
  const visible = fields.filter(field => !field.advanced)
  return [...new Set(visible.map(field => field.section || ''))].map(title => ({
    title, fields: visible.filter(field => (field.section || '') === title),
  }))
}

function initialModel(group: Group): Row {
  return initialSettingsModel(group)
}
function goToSection(title: string) {
  activeSection.value = title
  router.push({ query: { ...route.query, section: title } })
}
watch(() => props.groups, groups => {
  if (!groups.some(group => group.section === activeSection.value)) activeSection.value = groups[0]?.section || ''
  for (const group of groups) {
    const draft = drafts[group.key]
    // A refresh after a partial save must not replace unsaved edits.
    if (!draft || !changed(draft)) {
      const model = initialModel(group)
      drafts[group.key] = { model, initial: JSON.stringify(model), error: '' }
    }
  }
}, { immediate: true })
watch(() => route.query.section, value => {
  const requested = String(value || '')
  if (sections.value.some(section => section.title === requested)) activeSection.value = requested
  else if (sections.value[0]) activeSection.value = sections.value[0].title
}, { immediate: true })

async function confirmDiscard() {
  if (saving.value) return false
  if (!dirtyGroups.value.length) return true
  try {
    await ElMessageBox.confirm('尚有未保存的设置，确定放弃修改？', '未保存的设置', {
      type: 'warning', confirmButtonText: '放弃修改', cancelButtonText: '继续编辑',
    })
    return true
  } catch { return false }
}
function resetDrafts() {
  for (const group of props.groups) {
    const model = initialModel(group)
    drafts[group.key] = { model, initial: JSON.stringify(model), error: '' }
    forms.get(group.key)?.clearValidate()
  }
}
async function reset() {
  if (await confirmDiscard()) resetDrafts()
}
onBeforeRouteLeave(() => confirmDiscard())
onBeforeRouteUpdate((to, from) => to.fullPath === from.fullPath || confirmDiscard())
const beforeUnload = (event: BeforeUnloadEvent) => {
  if (dirtyGroups.value.length || saving.value) { event.preventDefault(); event.returnValue = '' }
}
window.addEventListener('beforeunload', beforeUnload)
onBeforeUnmount(() => window.removeEventListener('beforeunload', beforeUnload))

async function save() {
  if (saving.value || props.disabled || !dirtyGroups.value.length) return
  saving.value = true
  const pending = [...dirtyGroups.value]
  for (const group of pending) {
    if (group.advanced) expandedSections[group.section] = true
    if (group.fields.some(field => field.advanced && field.required)) expanded[group.key] = true
  }
  await nextTick()
  let valid = true
  for (const group of pending) {
    drafts[group.key]!.error = ''
    if (!await forms.get(group.key)?.validate().catch(() => false)) valid = false
  }
  if (!valid) { saving.value = false; return }
  const results: Row[] = []
  const failures: string[] = []
  // Endpoints are independent transactions. Keep failed groups dirty and report
  // partial success explicitly, without resubmitting groups already saved.
  for (const group of pending) {
    const draft = drafts[group.key]!
    const values = settingsPayload(group, draft.model)
    try {
      results.push(await group.submit(values))
      for (const field of group.fields) {
        if (field.type === 'password') draft.model[field.key] = ''
        if (field.key.startsWith('clear_') || field.key === '_clear_key') draft.model[field.key] = false
      }
      draft.initial = JSON.stringify(draft.model)
    } catch (error: any) {
      draft.error = error.message || '保存失败，请重试'
      failures.push(...pending.slice(results.length).map(item => item.title))
      break
    }
  }
  saving.value = false
  if (failures.length) {
    ElMessage.warning(`${results.length} 组已保存，${failures.length} 组未保存：${failures.join('、')}`)
  } else {
    ElMessage.success('设置已保存')
  }
  if (results.length) emit('saved', results)
}

defineExpose({ confirmDiscard, resetDrafts, saving, dirtyGroups })
</script>

<template>
  <div class="settings-editor">
    <nav class="settings-index" aria-label="本页设置章节">
      <button v-for="section in sections" :key="section.title" type="button"
        :class="{ active: activeSection === section.title }" :aria-current="activeSection === section.title ? 'location' : undefined"
        @click="goToSection(section.title)">
        {{ section.title }}
        <span v-if="section.groups.some(group => changed(drafts[group.key]!))" class="settings-index-dot" aria-label="有未保存修改" />
      </button>
      <div v-if="$slots.actions" class="settings-index-actions"><slot name="actions" /></div>
    </nav>
    <div class="settings-sections">
      <section v-for="section in visibleSections" :key="section.title" class="settings-section"
        :ref="(element: any) => { if (element) sectionElements.set(section.title, element); else sectionElements.delete(section.title) }">
        <div class="settings-section-heading">
          <button v-if="section.advanced" type="button" class="settings-section-toggle" :aria-expanded="!!expandedSections[section.title]"
            @click="expandedSections[section.title] = !expandedSections[section.title]">
            <h2>{{ section.title }}</h2><el-icon :class="{ expanded: expandedSections[section.title] }"><ArrowDown /></el-icon>
          </button>
          <h2 v-else>{{ section.title }}</h2>
          <p v-if="section.description" class="settings-section-description">{{ section.description }}</p>
          <slot :name="`section-${section.groups[0]?.key}`" />
        </div>
        <el-collapse-transition>
        <div v-show="!section.advanced || expandedSections[section.title]" class="settings-section-body">
        <div v-for="group in section.groups" :key="group.key" class="settings-group" :data-setting="group.key">
          <div class="settings-group-heading"><h3>{{ group.title }}</h3><span v-if="changed(drafts[group.key]!)" class="settings-dirty-marker">未保存</span></div>
          <p v-if="group.description" class="settings-group-description">{{ group.description }}</p>
        <el-alert v-if="drafts[group.key]!.error" :title="drafts[group.key]!.error"
          type="error" :closable="false" show-icon class="form-error" />
        <el-form :ref="(instance: any) => { if (instance) forms.set(group.key, instance); else forms.delete(group.key) }"
          :model="drafts[group.key]!.model" label-position="top" class="settings-fields"
          :disabled="saving || disabled" @submit.prevent="save">
          <template v-for="part in fieldSections(group.fields)" :key="part.title">
            <h4 v-if="part.title" class="settings-field-heading">{{ part.title }}</h4>
            <SettingField v-for="field in part.fields" :key="field.key" :field="field"
              :model="drafts[group.key]!.model" :segmented="['delivery-mode', 'seat-template', 'warranty'].includes(group.key)" :disabled="saving || disabled" />
          </template>
          <div v-if="group.fields.some(field => field.advanced)" class="settings-field-wide">
            <button type="button" class="settings-more" :aria-expanded="!!expanded[group.key]" @click="expanded[group.key] = !expanded[group.key]">
              {{ group.title }}高级选项<el-icon :class="{ expanded: expanded[group.key] }"><ArrowDown /></el-icon>
            </button>
            <el-collapse-transition><div v-show="expanded[group.key]" class="settings-advanced-fields">
              <SettingField v-for="field in group.fields.filter(field => field.advanced)" :key="field.key" :field="field"
                :model="drafts[group.key]!.model" :disabled="saving || disabled" />
            </div></el-collapse-transition>
          </div>
        </el-form>
        </div>
        </div>
        </el-collapse-transition>
      </section>
    </div>
    <slot />
    <footer class="settings-savebar">
      <span class="settings-save-state" aria-live="polite">
        <span class="settings-state-dot" :class="{ dirty: dirtyGroups.length }" />
        <template v-if="saving">正在保存…</template>
        <template v-else-if="dirtyGroups.length">{{ dirtyGroups.length }} 组设置未保存</template>
        <template v-else>无未保存更改</template>
      </span>
      <div class="header-actions">
        <el-button :icon="RefreshLeft" :disabled="saving || disabled || !dirtyGroups.length" @click="reset">重置</el-button>
        <el-button type="primary" :icon="Check" :loading="saving" :disabled="disabled || !dirtyGroups.length" @click="save">保存更改</el-button>
      </div>
    </footer>
  </div>
</template>

<style scoped>
.settings-editor { display: grid; grid-template-columns: minmax(0, 1fr); gap: 20px; align-items: start; }
.settings-index { display: flex; flex-wrap: wrap; gap: 6px; padding: 0 0 12px; border-bottom: 1px solid var(--el-border-color-light); }
.settings-index button { display: flex; align-items: center; gap: 8px; text-align: left; min-height: 36px; padding: 8px 12px; border: 0; border-radius: 6px; background: transparent; color: var(--el-text-color-regular); font: inherit; font-size: 13px; cursor: pointer; }
.settings-index button:hover { background: var(--el-fill-color-light); }
.settings-index button.active { background: var(--el-color-primary-light-9); color: var(--el-color-primary); font-weight: 600; }
.settings-index-dot { width: 6px; height: 6px; margin-left: auto; background: var(--el-color-warning); border-radius: 50%; }
.settings-index button:focus-visible, .settings-more:focus-visible, .settings-section-toggle:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: 3px; }
.settings-sections { min-width: 0; display: grid; gap: 20px; }
.settings-section { display: block; padding: 0; border: 1px solid var(--el-border-color-lighter); border-radius: 14px; background: var(--el-bg-color); overflow: hidden; scroll-margin-top: 18px; }
.settings-section-heading { display: flex; flex-direction: row; flex-wrap: wrap; align-items: center; gap: 6px 16px; padding: 22px 26px; border-bottom: 1px solid var(--el-border-color-lighter); background: var(--el-fill-color-extra-light); }
.settings-section-heading h2 { margin: 0; font-size: 16px; font-weight: 650; letter-spacing: 0; }
.settings-section-description { order: 3; flex: 0 0 100%; margin: 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.7; }
.settings-section-heading :deep(.settings-section-actions) { margin-left: auto; }
.settings-section-toggle { cursor: pointer; }
.settings-group { padding: 22px 26px 2px; }
.settings-group + .settings-group { border-top: 1px solid var(--el-border-color-lighter); }
.settings-group-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 16px; }
.settings-group-heading h3 { margin: 0; font-size: 13px; font-weight: 650; }
.settings-dirty-marker { position: static; padding: 2px 7px; border-radius: 4px; background: var(--el-color-warning-light-9); font-size: 11px; }
.settings-group-description { margin: -9px 0 18px; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.7; max-width: 720px; }
.settings-fields, .settings-advanced-fields { grid-template-columns: repeat(2, minmax(0, 1fr)); column-gap: 24px; }
.settings-field-heading { grid-column: 1 / -1; margin: 0 0 16px; padding-top: 16px; border-top: 1px solid var(--el-border-color-lighter); font-size: 13px; font-weight: 600; }
.settings-group[data-setting="epay"] .settings-fields { max-width: 840px; }
.settings-group[data-setting="epay"] :deep(.settings-switch-field) { flex-direction: row; align-items: center; gap: 20px; }
.settings-group[data-setting="epay"] :deep(.settings-switch-field .el-form-item__label) { margin-bottom: 0; flex: 1; }
.settings-group[data-setting="epay"] :deep(.settings-switch-field .el-form-item__content) { flex: 0 0 auto; }
.settings-group[data-setting="epay"] :deep(.settings-switch-field.settings-field-with-help) { flex-direction: column; align-items: stretch; gap: 6px; }
.settings-group[data-setting="epay"] :deep(.settings-switch-field.settings-field-with-help .el-form-item__content) { flex: 1 1 auto; width: 100%; }
.settings-group[data-setting="epay"] :deep(.settings-field-with-help .setting-field-help) { overflow-wrap: anywhere; }
.settings-more { padding: 0; margin: 0 0 18px; font-size: 12px; cursor: pointer; }
.settings-advanced-fields { padding: 18px 18px 0; margin-bottom: 20px; border: 1px dashed var(--el-border-color); border-radius: 9px; background: var(--el-fill-color-extra-light); }
.settings-savebar { grid-column: 1; position: sticky; bottom: 12px; margin-top: -8px; border: 1px solid var(--el-border-color-lighter); border-radius: 8px; padding: 14px 22px; box-shadow: var(--console-shadow); }
.settings-save-state { display: inline-flex; align-items: center; gap: 8px; font-size: 12px; }
.settings-state-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--el-color-success); }
.settings-state-dot.dirty { background: var(--el-color-warning); }
@media (max-width: 1200px) {
  .settings-editor { gap: 18px; }
  .settings-group, .settings-section-heading { padding-left: 20px; padding-right: 20px; }
}
@media (max-width: 900px) {
  .settings-editor { grid-template-columns: minmax(0, 1fr); gap: 16px; }
  .settings-index button { padding: 8px 10px; font-size: 12px; }
  .settings-savebar { grid-column: 1; bottom: 8px; }
}
@media (max-width: 600px) {
  .settings-section-heading { padding: 18px; }
  .settings-group { padding: 18px 18px 0; }
  .settings-fields, .settings-advanced-fields { grid-template-columns: minmax(0, 1fr); }
  .settings-savebar { padding: 12px 14px; gap: 10px; }
  .settings-save-state { flex-basis: 100%; }
  .settings-savebar .header-actions { width: 100%; justify-content: flex-end; }
  .settings-advanced-fields { padding: 14px 12px 0; }
}
</style>
