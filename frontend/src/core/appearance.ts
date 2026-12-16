import { computed, nextTick, ref } from 'vue'

const media = window.matchMedia('(prefers-color-scheme: dark)')
function savedTheme(): string {
  try { return localStorage.getItem('console:theme') || 'system' } catch { return 'system' }
}
const preference = ref(savedTheme())
const systemDark = ref(media.matches)
export const dark = computed(() => preference.value === 'dark' || (preference.value !== 'light' && systemDark.value))
export const themeChanging = ref(false)
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)')
let activeTransition: ViewTransition | undefined
function apply() {
  document.documentElement.classList.toggle('dark', dark.value)
  document.documentElement.style.colorScheme = dark.value ? 'dark' : 'light'
}
export async function toggleTheme(event?: MouseEvent) {
  if (themeChanging.value) return
  const target = dark.value ? 'light' : 'dark'
  const root = document.documentElement
  const button = event?.currentTarget instanceof HTMLElement ? event.currentTarget : undefined
  const bounds = button?.getBoundingClientRect()
  const x = bounds ? bounds.x + bounds.width / 2 : window.innerWidth - 32
  const y = bounds ? bounds.y + bounds.height / 2 : 28
  const radius = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y))
  let applied = false
  const commit = () => {
    if (applied) return
    applied = true
    preference.value = target
    try { localStorage.setItem('console:theme', target) } catch {}
    apply()
  }
  if (reducedMotion.matches || document.hidden) { commit(); return }
  themeChanging.value = true
  try {
    if (!document.startViewTransition) {
      root.classList.add('theme-fade')
      // Establish the transition styles before changing the color variables.
      void root.offsetWidth
      commit()
      await new Promise(resolve => window.setTimeout(resolve, 240))
      return
    }
    root.classList.add('theme-reveal')
    const transition = document.startViewTransition(async () => { commit(); await nextTick() })
    activeTransition = transition
    // A navigation or a hidden tab can skip the browser snapshot. Consume all
    // transition promises so interruption never becomes an unhandled error.
    const finished = transition.finished.catch(() => {})
    const updated = transition.updateCallbackDone.catch(() => {})
    try {
      await transition.ready
      const animation = root.animate({
        clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${radius}px at ${x}px ${y}px)`],
      }, { duration: 420, easing: 'cubic-bezier(.4, 0, .2, 1)', pseudoElement: '::view-transition-new(root)' })
      await animation.finished.catch(() => {})
    } catch { transition.skipTransition() }
    await updated
    await finished
  } catch {
    activeTransition?.skipTransition()
  } finally {
    commit()
    activeTransition = undefined
    root.classList.remove('theme-reveal', 'theme-fade')
    themeChanging.value = false
  }
}
function interrupt() { activeTransition?.skipTransition() }
media.addEventListener('change', event => { interrupt(); systemDark.value = event.matches; apply() })
reducedMotion.addEventListener('change', event => { if (event.matches) interrupt() })
window.addEventListener('pagehide', interrupt)
document.addEventListener('visibilitychange', () => { if (document.hidden) interrupt() })
window.addEventListener('storage', event => {
  if (event.key === 'console:theme' || event.key === null) { interrupt(); preference.value = savedTheme(); apply() }
})
apply()
