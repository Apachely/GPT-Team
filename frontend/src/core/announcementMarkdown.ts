let loading: Promise<void> | undefined

export async function renderAnnouncement(markdown: string): Promise<string> {
  if (!(window as any).markdownit) {
    loading ||= new Promise((resolve, reject) => {
      const script = document.createElement('script')
      script.src = '/static/js/vendor/markdown-it.min.js'
      script.onload = () => resolve()
      script.onerror = () => { loading = undefined; script.remove(); reject(new Error('公告内容加载失败')) }
      document.head.appendChild(script)
    })
    await loading
  }
  const parser = (window as any).markdownit({ html: false, breaks: true, linkify: false }).disable('image')
  const body = document.createElement('div')
  body.innerHTML = parser.render(markdown || '')
  body.querySelectorAll('a').forEach(link => {
    link.target = '_blank'
    link.rel = 'noopener noreferrer'
  })
  return body.innerHTML
}
