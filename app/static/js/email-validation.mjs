// Immediate input feedback; the server remains the authoritative validator.
export const invalidEmailMessage = '邮箱格式不正确，请填写单个完整邮箱（例如 name@example.com），邮箱后缀不限';

export function inviteEmailError(value) {
  if (typeof value !== 'string' || /[\r\n\0]/.test(value)) return invalidEmailMessage;
  const email = value.trim();
  const parts = email.split('@');
  if (parts.length !== 2 || new TextEncoder().encode(email).length > 254) return invalidEmailMessage;
  const [local, domain] = parts;
  if (!local || new TextEncoder().encode(local).length > 64 ||
      !/^[a-z0-9.!#$%&'*+/=?^_`{|}~\p{L}\p{M}\p{N}-]+$/iu.test(local) ||
      local.startsWith('.') || local.endsWith('.') || local.includes('..')) return invalidEmailMessage;
  const labels = domain.split('.');
  if (labels.length < 2 || labels.some(label => !label || label.length > 63 ||
      !/^[\p{L}\p{M}\p{N}-]+$/u.test(label) || label.startsWith('-') || label.endsWith('-')) ||
      /^\d+$/.test(labels.at(-1))) return invalidEmailMessage;
  return '';
}
