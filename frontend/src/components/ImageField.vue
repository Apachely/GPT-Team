<script setup lang="ts">
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Upload, Delete } from '@element-plus/icons-vue'
defineProps<{ modelValue?: string; disabled?: boolean; label: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()
const input = ref<HTMLInputElement>()
async function upload(event: Event) {
  const target = event.target as HTMLInputElement
  const file = target.files?.[0]
  target.value = ''
  if (!file) return
  if (!['image/png', 'image/jpeg', 'image/webp', 'image/gif'].includes(file.type) || file.size > 1024 * 1024) {
    ElMessage.error('请选择不超过 1 MB 的 PNG、JPG、WebP 或 GIF 图片')
    return
  }
  const reader = new FileReader()
  reader.onload = () => emit('update:modelValue', String(reader.result))
  reader.onerror = () => ElMessage.error('图片读取失败')
  reader.readAsDataURL(file)
}
</script>
<template>
  <div class="image-field">
    <el-avatar shape="square" :size="44" :src="modelValue || undefined">{{ label.slice(0, 1) }}</el-avatar>
    <input ref="input" type="file" accept="image/png,image/jpeg,image/webp,image/gif" hidden :disabled="disabled" @change="upload" />
    <el-button :icon="Upload" :disabled="disabled" @click="input?.click()">上传图片</el-button>
    <el-tooltip content="移除图片"><el-button :icon="Delete" :disabled="disabled || !modelValue" :aria-label="`移除${label}`" @click="emit('update:modelValue', '')" /></el-tooltip>
  </div>
</template>
