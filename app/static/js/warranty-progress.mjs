/** Provider-backed milestones. Completion is never estimated from elapsed time. */
export function warrantyProgress(operation, snapshot = {}) {
  const op = operation || {};
  const replace = op.kind === 'replace' || !!op.old_binding_id;
  const closed = op.kind === 'close';
  const complete = ['completed', 'succeeded', 'destroyed'].includes(op.status);
  const failed = ['failed', 'partial_failed', 'partial_failure', 'cancelled'].includes(op.status);
  const uncertain = ['review', 'unknown', 'needs_review'].includes(op.status);
  const waitingUser = op.status === 'waiting_user';
  const old = (snapshot.bindings || []).find(item => String(item.id) === String(op.old_binding_id));
  const removalPhase = op.remove_phase || old?.remove_phase;
  const queued = !!op.operation_id;
  const prepared = !!op.team_id || !!op.old_released || ['sending', 'uncertain', 'accepted'].includes(op.invite_phase) || complete;
  const released = !!op.old_released;
  const invited = op.invite_phase === 'accepted' || (complete && !closed);
  const rows = closed ? [
    { id: 'queued', label: '停止本卡授权', done: queued },
    { id: 'remove', label: '清理本卡绑定', done: complete },
    { id: 'complete', label: '清理完成', done: complete },
  ] : [
    { id: 'queued', label: '提交确认', done: queued },
    { id: 'prepare', label: '核对并预留席位', done: prepared },
    ...(replace ? [{ id: 'remove', label: '解除旧账号', done: released }] : []),
    { id: 'invite', label: '邀请新账号', done: invited },
    { id: 'complete', label: '更新绑定结果', done: complete },
  ];
  let current = rows.findIndex(row => !row.done);
  if (current < 0) current = rows.length - 1;
  const waitingRemoval = !released && replace &&
    (op.stage === 'awaiting_removal_visibility' || removalPhase === 'confirming');
  const needsReview = uncertain && !waitingRemoval;
  const anonymousUidMismatch = op.stage === 'failed_anonymous_uid_unmatched';
  const queueWaiting = !closed && op.status === 'queued' && op.queue_waiting === true;
  return {
    rows: rows.map((row, index) => ({ ...row,
      state: row.done ? 'done' : index === current ? failed ? 'stopped' : (uncertain || waitingUser) ? 'waiting' : 'current' : 'pending',
    })),
    current: rows[current].label,
    tone: complete ? 'success' : failed ? 'error' : (uncertain || waitingUser) ? 'waiting' : 'active',
    title: complete ? closed ? '本卡清理已完成' : '本次绑定已完成'
      : failed ? op.status === 'cancelled' ? '本次排队已取消'
        : anonymousUidMismatch ? '账号无法识别，请更换邮箱'
        : '本次操作未完成'
      : queueWaiting ? '您正在排队中'
      : waitingUser ? '需要你手动移出旧账号'
      : waitingRemoval ? '等待旧账号移除结果同步'
      : needsReview ? '正在核对远端结果' : rows[current].label,
    hint: complete ? '' : failed
      ? anonymousUidMismatch ? '官方没有返回可匹配的 UID，本次操作已释放；请更换邮箱后重新兑换。'
        : '请查看结果说明，再决定下一步。'
      : queueWaiting ? `前面还有 ${Math.max(0, Number(op.ahead_count) || 0)} 个兑换任务（含正在处理的任务）。当前同时处理 ${Math.max(1, Number(op.max_running) || 1)} 个兑换，请稍候。`
      : waitingUser ? '请用旧账号退出该工作区，然后点“我已退出，继续”，系统会自动确认。'
      : waitingRemoval ? '删除请求已成功返回，列表同步后会自动继续。'
      : needsReview ? '系统会自动核实结果；也可点“重新核查”立即确认，超时未成功会自动释放名额。'
      : '进度随服务器的实际处理结果更新。',
  };
}
