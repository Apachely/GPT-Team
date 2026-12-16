<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Bell, Present, Tools, WarningFilled, Document } from '@element-plus/icons-vue'
import type { Row } from '../core/api'
import { time } from '../core/format.mjs'
import { announcementTemplates, noticeTemplate } from '../core/announcementPresentation.mjs'
import { renderAnnouncement } from '../core/announcementMarkdown'

const props = defineProps<{ notice: Row }>()
const html = ref('')
const template = computed(() => noticeTemplate(props.notice.template))
const icons = { notice: Bell, promo: Present, maintenance: Tools, urgent: WarningFilled, policy: Document }
let revision = 0
watch(() => props.notice.markdown, async value => {
  const current = ++revision
  html.value = ''
  try {
    const rendered = await renderAnnouncement(String(value || ''))
    if (current === revision) html.value = rendered
  } catch { /* Plain text is always available if the renderer cannot load. */ }
}, { immediate: true })
</script>

<template>
  <article :class="['announcement-content', `notice-theme-${template}`]">
    <header class="announcement-heading">
      <span class="announcement-emblem"><el-icon><component :is="icons[template as keyof typeof icons]" /></el-icon></span>
      <div class="announcement-heading-copy">
        <div class="announcement-category">{{ announcementTemplates[template] }}<span v-if="notice.is_pinned" class="announcement-pin">置顶</span></div>
        <h2>{{ notice.title || '平台公告' }}</h2>
        <time v-if="notice.updated_at">{{ time(notice.updated_at) }}</time>
      </div>
    </header>
    <div v-if="html" :key="`${notice.id}:${notice.updated_at}`" class="announcement-copy" v-html="html" />
    <div v-else class="announcement-copy announcement-plain">{{ notice.markdown }}</div>
  </article>
</template>

<style>
.announcement-modal.el-dialog { padding: 0; width: 560px; max-width: calc(100vw - 28px); border-radius: 8px; overflow: hidden; }
.announcement-modal .el-dialog__header { margin: 0; padding: 0; }
.announcement-modal .el-dialog__headerbtn { z-index: 2; width: 44px; height: 44px; }
.announcement-modal .el-dialog__body { padding: 0; max-height: min(600px, calc(100dvh - 150px)); overflow: auto; }
.announcement-modal .el-dialog__footer { padding: 16px 24px; border-top: 1px solid var(--el-border-color-lighter); }
.announcement-content { --notice-accent: #2563eb; --notice-tint: #eff6ff; border-top: 4px solid var(--notice-accent); color: var(--el-text-color-primary); letter-spacing: 0; }
.notice-theme-promo { --notice-accent: #b42378; --notice-tint: #fdf2f8; }
.notice-theme-maintenance { --notice-accent: #a16207; --notice-tint: #fffbeb; }
.notice-theme-urgent { --notice-accent: #dc2626; --notice-tint: #fef2f2; }
.notice-theme-policy { --notice-accent: #0f766e; --notice-tint: #f0fdfa; }
.announcement-heading { display: flex; gap: 16px; padding: 28px 48px 20px 24px; background: var(--notice-tint); }
.announcement-emblem { flex: 0 0 44px; height: 44px; display: grid; place-items: center; border: 1px solid currentColor; border-radius: 8px; color: var(--notice-accent); font-size: 22px; }
.announcement-heading-copy { min-width: 0; }
.announcement-category { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; color: var(--notice-accent); font-size: 12px; font-weight: 600; }
.announcement-pin { color: var(--el-text-color-secondary); font-size: 11px; }
.announcement-heading h2 { margin: 8px 0; font-size: 20px; line-height: 1.5; font-weight: 650; overflow-wrap: anywhere; }
.announcement-heading time { color: var(--el-text-color-secondary); font-size: 12px; }
.announcement-copy { padding: 22px 24px 26px; font-size: 15px; line-height: 1.85; overflow-wrap: anywhere; }
.announcement-plain { white-space: pre-wrap; }
.announcement-copy > :first-child { margin-top: 0; }
.announcement-copy > :last-child { margin-bottom: 0; }
.announcement-copy :is(h1,h2,h3,h4,h5,h6) { font-size: 16px; margin: 20px 0 8px; }
.announcement-copy a { color: var(--el-color-primary); text-decoration: underline; }
.announcement-copy pre { padding: 12px; white-space: pre-wrap; background: var(--el-fill-color-light); }
.announcement-copy blockquote { border-left: 3px solid var(--notice-accent); margin: 16px 0; padding-left: 14px; color: var(--el-text-color-regular); }
.announcement-copy table { display: block; max-width: 100%; overflow: auto; border-collapse: collapse; }
.announcement-copy :is(td, th) { padding: 6px 10px; border: 1px solid var(--el-border-color); }
html.dark .announcement-content { --notice-accent: #82b2ff; --notice-tint: #192a43; }
html.dark .notice-theme-promo { --notice-accent: #f0a3cd; --notice-tint: #352331; }
html.dark .notice-theme-maintenance { --notice-accent: #eac66a; --notice-tint: #332e20; }
html.dark .notice-theme-urgent { --notice-accent: #ffa0a0; --notice-tint: #372324; }
html.dark .notice-theme-policy { --notice-accent: #71d8cd; --notice-tint: #1c3432; }
@media (max-width: 520px) {
  .announcement-heading { gap: 12px; padding: 24px 40px 18px 18px; }
  .announcement-heading h2 { font-size: 18px; }
  .announcement-copy { padding: 18px; }
  .announcement-modal .el-dialog__footer { padding: 14px 18px; }
}
</style>
