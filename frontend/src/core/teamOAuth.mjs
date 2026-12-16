export function authorizationDraft(data) {
  if (!data?.authorize_url || !data.code_verifier || !data.state || !data.client_id) {
    throw new Error('授权链接不完整，请重新生成')
  }
  const url = new URL(data.authorize_url)
  if (url.origin !== 'https://auth.openai.com' || url.pathname !== '/oauth/authorize' || url.username || url.password) {
    throw new Error('授权地址无效，请重新生成')
  }
  const redirect = data.redirect_uri || url.searchParams.get('redirect_uri')
  if (!redirect || redirect !== url.searchParams.get('redirect_uri') ||
    url.searchParams.get('state') !== data.state || url.searchParams.get('client_id') !== data.client_id) {
    throw new Error('授权参数不一致，请重新生成')
  }
  return { authorize_url: url.href, code_verifier: data.code_verifier, state: data.state,
    client_id: data.client_id, redirect_uri: redirect }
}

export function callbackRequest(text, draft) {
  if (!draft) throw new Error('请先生成授权链接')
  let url
  try { url = new URL(text.trim()) } catch { throw new Error('请粘贴登录完成后的完整回调地址') }
  const expected = new URL(draft.redirect_uri)
  if (url.origin !== expected.origin || url.pathname !== expected.pathname || url.username || url.password || url.hash) {
    throw new Error('这不是本次授权的回调地址')
  }
  if (url.searchParams.getAll('state').length !== 1 || url.searchParams.get('state') !== draft.state) {
    throw new Error('回调不属于本次授权，请使用当前授权页面完成登录')
  }
  if (url.searchParams.has('error')) throw new Error('授权未通过，请重新打开授权页面')
  if (['access_token', 'refresh_token', 'id_token', 'client_id'].some(key => url.searchParams.has(key))) {
    throw new Error('回调包含不匹配的授权参数，请重新授权')
  }
  if (url.searchParams.getAll('code').length !== 1 || !url.searchParams.get('code')?.trim()) {
    throw new Error('回调中没有有效授权结果，请完成登录后再试')
  }
  return { callback_text: url.href, code_verifier: draft.code_verifier, expected_state: draft.state,
    client_id: draft.client_id, redirect_uri: draft.redirect_uri }
}

export function importCredentials(data, draft) {
  if (!data?.access_token && !data?.refresh_token) throw new Error('未取得有效授权凭据，请重新授权')
  if (data.client_id && data.client_id !== draft.client_id) throw new Error('授权凭据不匹配，请重新授权')
  return { import_type: 'single', access_token: data.access_token || '', refresh_token: data.refresh_token || '',
    id_token: data.id_token || '', client_id: draft.client_id }
}
