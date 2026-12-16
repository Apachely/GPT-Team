import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'
import 'element-plus/theme-chalk/dark/css-vars.css'
import App from './App.vue'
import { router } from './router'
import './styles.css'
import './adminReadable.css'
const app = createApp(App).use(createPinia()).use(router).use(ElementPlus, { locale: zhCn, size: 'default' })
// Resolve lazy deep links before authentication can redirect an expired session.
void router.isReady().then(() => app.mount('#app'))
