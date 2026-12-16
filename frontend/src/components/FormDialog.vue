<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import type { FormInstance } from 'element-plus'
import { ElMessage, ElMessageBox } from 'element-plus'
import type { Field, FormSpec } from '../core/forms'
import type { Row } from '../core/api'
import { Upload, QuestionFilled } from '@element-plus/icons-vue'
const props = defineProps<{ spec: FormSpec | null }>()
const emit = defineEmits<{ close: []; saved: [result: any] }>()
const model = reactive<Row>({})
const form = ref<FormInstance>()
const saving = ref(false)
const busy = computed(() => saving.value || !!props.spec?.extraBusy?.())
const disabled = (field: Field) => busy.value || !!field.disabled || !!field.disabledWhen?.(model)
const error = ref('')
const fileInput = ref<HTMLInputElement>()
const filename = ref('')
const reviewAccepted = ref(false)
// Size is based on the schema, not currently visible fields, to avoid jumps
// when a delivery mode or an optional field changes.
const columns = computed(() => props.spec?.columns || ((props.spec?.fields.length || 0) >= 3 ? 2 : 1))
const width = computed(() => columns.value === 2 ? '820px' : props.spec?.review || props.spec?.fields.some(field => field.type === 'textarea') ? '640px' : '460px')
const sections = computed(() => [...new Set(props.spec?.fields.map(field => field.section || '') || [])].map(title => ({
  title, fields: props.spec!.fields.filter(field => (field.section || '') === title && (!field.visible || field.visible(model))),
})).filter(section => section.fields.length))
const summary = computed(() => props.spec?.summary?.(model) || '')
const fileVisible = computed(() => {
  const field = props.spec?.fields.find(field => field.key === props.spec?.fileImport?.field)
  return !!props.spec?.fileImport && field && (!field.visible || field.visible(model))
})
let initial = ''
const serialized = () => JSON.stringify(Object.fromEntries(Object.entries(model).filter(([key]) => !props.spec?.transientFields?.includes(key))))
watch(() => props.spec, spec => {
  Object.keys(model).forEach(key => delete model[key])
  spec?.fields.forEach(field => { model[field.key] = spec.values?.[field.key] ?? field.default ?? (field.type === 'switch' ? false : field.type === 'number' ? undefined : '') })
  initial = serialized()
  error.value = ''
  filename.value = ''
  reviewAccepted.value = false
}, { immediate: true })
watch(() => model.quantity, () => { reviewAccepted.value = false })
async function close() {
  if (busy.value) return
  if (initial !== serialized() || props.spec?.extraDirty?.()) {
    try { await ElMessageBox.confirm('尚有未保存的内容，确定关闭？', '放弃修改', { type: 'warning', confirmButtonText: '放弃修改', cancelButtonText: '继续编辑' }) } catch { return }
  }
  emit('close')
}
async function save() {
  if (!props.spec || busy.value) return
  if (props.spec.review && !reviewAccepted.value) { error.value = '请先阅读并勾选确认商品规则'; return }
  saving.value = true
  error.value = ''
  try {
    if (!await form.value?.validate().catch(() => false)) return
    const values: Row = {}
    props.spec.fields.forEach(field => {
      if (props.spec!.transientFields?.includes(field.key)) return
      if (props.spec!.includeHidden || !field.visible || field.visible(model)) {
        const value = field.type === 'datetime' && !model[field.key] ? null : model[field.key]
        if (value !== undefined) values[field.key] = value
      }
    })
    const result = await props.spec.submit({ ...values, ...(props.spec.review ? { review_accepted: true } : {}) })
    ElMessage.success(result?.message || '已保存')
    emit('saved', result)
    emit('close')
  } catch (e: any) { error.value = e.message } finally { saving.value = false }
}
async function importFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || !props.spec?.fileImport) return
  if (file.size > 10 * 1024 * 1024) { error.value = '文件不能超过 10 MB'; return }
  try { model[props.spec.fileImport.field] = await file.text(); filename.value = file.name; error.value = '' } catch { error.value = '无法读取文件' }
}
</script>
<template>
  <el-dialog :model-value="!!spec" :title="spec?.title" :width="width" class="console-form-dialog"
    :class="{ 'dialog-two-columns': columns === 2 }" align-center :before-close="close" :close-on-click-modal="false" destroy-on-close>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="form-error" />
    <section v-if="spec?.review" class="purchase-review" aria-label="采购规则详情">
      <h2>{{ spec.review.title }}</h2>
      <p v-if="spec.review.description">{{ spec.review.description }}</p>
      <dl><div v-for="[label, value] in spec.review.rows" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div></dl>
    </section>
    <el-form ref="form" :model="model" label-position="top" @submit.prevent="save">
      <el-form-item v-if="fileVisible" label="导入文件" class="dialog-file-import">
        <input ref="fileInput" type="file" :accept="spec?.fileImport?.accept" :disabled="busy" aria-label="导入文件" hidden @change="importFile" />
        <el-button :icon="Upload" :disabled="busy" @click="fileInput?.click()">选择文件</el-button><span v-if="filename" class="import-filename">{{ filename }}</span>
      </el-form-item>
      <section v-for="section in sections" :key="section.title" class="dialog-form-section">
        <h2 v-if="section.title" class="dialog-section-title">{{ section.title }}</h2>
        <div class="dialog-form-grid">
        <el-form-item v-for="field in section.fields" :key="field.key" :label="field.label" :prop="field.key"
          :data-field="field.key" :class="{ 'dialog-field-wide': field.wide || field.type === 'textarea', 'dialog-switch-field': field.type === 'switch' }"
          :rules="field.required ? [{ required: true, message: `请填写${field.label}`, trigger: 'blur' }] : []">
          <template v-if="field.help" #label>
            <span class="field-label-help">{{ field.label }}<el-tooltip :content="field.help" placement="top" :show-after="150" :enterable="false" popper-class="field-help-tooltip"><el-icon tabindex="0" :aria-label="`${field.label}填写说明`"><QuestionFilled /></el-icon></el-tooltip></span>
          </template>
          <el-switch v-if="field.type === 'switch'" v-model="model[field.key]" :disabled="disabled(field)" :aria-label="field.label" />
          <el-segmented v-else-if="field.type === 'select' && field.segmented" v-model="model[field.key]" :options="field.options" :disabled="disabled(field)" :aria-label="field.label" @change="field.onChange?.($event, model)" />
          <el-select v-else-if="field.type === 'select'" v-model="model[field.key]" :disabled="disabled(field)" :aria-label="field.label" :multiple="field.multiple" :collapse-tags="field.multiple" :collapse-tags-tooltip="field.multiple" filterable @change="field.onChange?.($event, model)">
            <el-option v-for="opt in field.options" :key="String(opt.value)" :label="opt.label" :value="opt.value" />
          </el-select>
          <el-input-number v-else-if="field.type === 'number'" v-model="model[field.key]" :min="field.min" :max="field.max" :precision="field.precision" :placeholder="field.placeholder" :disabled="disabled(field)" controls-position="right" :aria-label="field.label" />
          <el-date-picker v-else-if="field.type === 'datetime'" v-model="model[field.key]" type="datetime" value-format="YYYY-MM-DDTHH:mm:ss" :disabled="disabled(field)" :aria-label="field.label" />
          <el-date-picker v-else-if="field.type === 'date'" v-model="model[field.key]" type="date" value-format="YYYY-MM-DD" :disabled="disabled(field)" :aria-label="field.label" />
          <el-input v-else v-model="model[field.key]" :type="field.type === 'password' ? 'password' : field.type === 'textarea' ? 'textarea' : 'text'" :show-password="field.type === 'password'" :rows="field.type === 'textarea' ? field.rows || 5 : undefined" :placeholder="field.placeholder" :disabled="disabled(field)" :aria-label="field.label" autocomplete="off" />
        </el-form-item>
        </div>
      </section>
    </el-form>
    <el-checkbox v-if="spec?.review" v-model="reviewAccepted" class="purchase-review-check" :disabled="busy">{{ spec.review.label }}</el-checkbox>
    <slot name="extra" :model="model" />
    <template #footer><slot name="footer" :model="model" :busy="busy" :close="close" :save="save"><span v-if="summary" class="form-summary" :class="{ 'form-summary-detailed': summary.length > 100 }">{{ summary }}</span><el-button :disabled="busy" @click="close">取消</el-button><el-button type="primary" :loading="busy" :disabled="!!spec?.review && !reviewAccepted" @click="save">{{ spec?.submitLabel || '保存' }}</el-button></slot></template>
  </el-dialog>
</template>
<style scoped>
.purchase-review { margin-bottom: 20px; }
.purchase-review h2 { font-size: 15px; margin: 0 0 12px; }
.purchase-review > p { font-size: 12px; line-height: 1.7; margin: 0 0 14px; color: var(--el-text-color-regular); overflow-wrap: anywhere; }
.purchase-review dl { margin: 0; border-top: 1px solid var(--el-border-color-lighter); }
.purchase-review dl > div { display: grid; grid-template-columns: 78px minmax(0, 1fr); gap: 12px; padding: 10px 0; border-bottom: 1px solid var(--el-border-color-lighter); font-size: 12px; line-height: 1.65; }
.purchase-review dt { color: var(--el-text-color-secondary); }
.purchase-review dd { margin: 0; overflow-wrap: anywhere; }
.purchase-review-check { white-space: normal; height: auto; align-items: flex-start; margin: 2px 0 8px; }
.purchase-review-check :deep(.el-checkbox__label) { white-space: normal; line-height: 1.65; }
.purchase-review-check :deep(.el-checkbox__input) { padding-top: 4px; }
</style>
