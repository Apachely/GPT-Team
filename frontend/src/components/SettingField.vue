<script setup lang="ts">
import type { Field } from '../core/forms'
import type { Row } from '../core/api'
import ImageField from './ImageField.vue'
defineProps<{ field: Field & { secretConfigured?: boolean }; model: Row; segmented?: boolean; disabled?: boolean }>()
</script>
<template>
  <el-form-item v-if="!field.visible || field.visible(model)" :label="field.label" :prop="field.key"
    class="setting-field" :class="{ 'settings-field-wide': field.wide, 'settings-switch-field': field.type === 'switch', 'settings-field-with-help': !!field.help }"
    :rules="field.required ? [{ required: true, message: `请填写${field.label}`, trigger: 'blur' }] : []">
    <div v-if="field.type === 'switch'" class="setting-switch-control">
      <el-switch v-model="model[field.key]" :disabled="disabled || field.disabled" :aria-label="field.label" />
      <span :class="{ enabled: model[field.key] }">{{ model[field.key] ? '已开启' : '已关闭' }}</span>
    </div>
    <el-segmented v-else-if="field.type === 'select' && segmented" v-model="model[field.key]" :options="field.options"
      :disabled="disabled || field.disabled" :aria-label="field.label" />
    <el-select v-else-if="field.type === 'select'" v-model="model[field.key]" :disabled="disabled || field.disabled" :aria-label="field.label">
      <el-option v-for="option in field.options" :key="String(option.value)" :label="option.label" :value="option.value" />
    </el-select>
    <el-input-number v-else-if="field.type === 'number'" v-model="model[field.key]" :min="field.min" :max="field.max"
      :key="disabled || field.disabled ? 'disabled' : 'enabled'"
      :precision="field.precision" :disabled="disabled || field.disabled" controls-position="right" :aria-label="field.label" />
    <ImageField v-else-if="field.type === 'image'" v-model="model[field.key]" :label="field.label" :disabled="disabled || field.disabled" />
    <el-input v-else v-model="model[field.key]" :type="field.type === 'password' ? 'password' : field.type === 'textarea' ? 'textarea' : 'text'"
      :show-password="field.type === 'password'" :rows="field.type === 'textarea' ? 4 : undefined"
      :placeholder="field.placeholder" :disabled="disabled || field.disabled" :aria-label="field.label" :autocomplete="field.type === 'password' ? 'new-password' : 'off'" />
    <p v-if="field.type === 'password' && field.secretConfigured !== undefined" class="setting-secret-state" :class="{ configured: field.secretConfigured }">
      {{ field.secretConfigured ? '已保存密钥 · 留空保留原值' : '尚未配置密钥' }}
    </p>
    <p v-if="field.help" class="setting-field-help">{{ field.help }}</p>
  </el-form-item>
</template>

<style scoped>
.setting-field.el-form-item { display: flex; flex-direction: column; align-items: stretch; min-width: 0; }
.setting-field :deep(.el-form-item__label) { width: auto !important; min-width: 0 !important; height: auto; min-height: 0; line-height: 1.6; margin-bottom: 7px; padding: 0; color: var(--el-text-color-regular); font-size: 12px; }
.setting-field :deep(.el-form-item__content) { display: flex; flex-direction: column; align-items: stretch; flex: 1 1 auto; min-width: 0; line-height: 1.6; }
.setting-field :deep(.el-input), .setting-field :deep(.el-select) { max-width: none; width: 100%; }
.setting-field :deep(.el-input-number) { max-width: none; width: 100%; }
.setting-field :deep(.el-input__wrapper), .setting-field :deep(.el-select__wrapper) { min-height: 36px; }
.setting-field :deep(.el-segmented) { width: fit-content; min-height: 36px; padding: 4px; }
.setting-field :deep(.el-segmented__group) { flex-wrap: wrap; }
.setting-switch-control { display: flex; align-items: center; gap: 10px; min-height: 36px; }
.setting-switch-control > span { color: var(--el-text-color-secondary); font-size: 12px; }
.setting-switch-control > span.enabled { color: var(--el-color-primary); }
.setting-field-help, .setting-secret-state { margin: 7px 0 0; color: var(--el-text-color-secondary); font-size: 11px; line-height: 1.75; }
.setting-secret-state.configured { color: var(--el-color-primary); }
@media (max-width: 1199px) {
  .setting-field.settings-switch-field { flex-direction: column; align-items: stretch; gap: 0; }
  .setting-field.settings-switch-field :deep(.el-form-item__content) { flex: 1 1 auto; }
}
</style>
