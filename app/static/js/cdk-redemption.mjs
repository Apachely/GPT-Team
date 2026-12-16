export const CDK_BATCH_LIMIT = 20

export function parseCdkInput(value, batch = true) {
  const source = String(value || '')
  if (source.length > 65536) throw new Error('卡密内容过长，请分批兑换')
  const lines = (batch ? source.split(/\r?\n/) : [source]).map(code => code.trim()).filter(Boolean)
  const codes = [...new Set(lines)]
  if (!codes.length) throw new Error('请输入卡密')
  if (codes.length > CDK_BATCH_LIMIT) throw new Error(`每批最多兑换 ${CDK_BATCH_LIMIT} 张不同卡密`)
  return { codes, duplicates: lines.length - codes.length }
}

export function maskCdkCode(code) {
  return code.length > 8 ? `${code.slice(0, 3)}…${code.slice(-3)}` : '••••••'
}

export async function redeemCdkBatch(codes, redeem, onResult = (_item, _results) => {}, canContinue = () => true) {
  const results = []
  const retryCodes = []
  let stopped = false
  for (let index = 0; index < codes.length; index += 1) {
    const code = codes[index]
    const item = { index: index + 1, maskedCode: maskCdkCode(code), status: 'unprocessed', message: '未处理' }
    if (stopped || !canContinue()) {
      retryCodes.push(code)
    } else {
      try {
        const data = await redeem(code)
        if (!data || data.success !== true) throw new Error('未能确认兑换结果，请先核对兑换记录后重试')
        Object.assign(item, { status: 'success', data,
          message: data.idempotent === true ? '已兑换，已返回原记录' : '兑换成功' })
      } catch (error) {
        const status = Number(error?.status || 0)
        const uncertain = !status || status >= 500
        stopped = uncertain || [401, 403, 429].includes(status)
        let message = uncertain ? '结果待确认，请先核对兑换记录后重试' : String(error?.message || '兑换失败')
        // Never reflect a submitted secret through server error text.
        for (const secret of codes) message = message.split(secret).join(maskCdkCode(secret))
        Object.assign(item, { status: uncertain ? 'uncertain' : 'failed', message: message.slice(0, 280) })
        retryCodes.push(code)
      }
    }
    results.push(item)
    onResult(item, results)
  }
  return { results, retryCodes, stopped }
}
