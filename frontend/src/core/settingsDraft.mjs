/** Secrets are write-only: never turn a returned mask into a replacement value. */
export function initialSettingsModel(group) {
  return Object.fromEntries(group.fields.map(field => [field.key,
    field.type === 'password' ? ''
      : group.values?.[field.key] ?? field.default ?? (field.type === 'switch' ? false : field.type === 'number' ? undefined : ''),
  ]));
}

export function settingsPayload(group, model) {
  const values = {};
  for (const field of group.fields) {
    if (!group.includeHidden && field.visible && !field.visible(model)) continue;
    const value = model[field.key];
    if (value === undefined || (field.type === 'password' && !field.required && value === '')) continue;
    values[field.key] = value;
  }
  return values;
}
