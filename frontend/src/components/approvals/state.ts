/** 只根据服务端状态与身份决定按钮，不在页面上重新计算风险或权限。 */

export interface ApprovalEvent {
  id: string
  event: string
  status: string
  subject: string
  parameter_summary: string
  expires_at: string
  execution_count: number
  result_code: string
  requester_id: string
  approver_id?: string | null
}

const OPEN = new Set(['pending', 'approved'])

export function visibleApprovals<T extends { status: string }>(rows: T[], openOnly: boolean): T[] {
  if (!openOnly) return rows
  return rows.filter((row) => OPEN.has(row.status))
}

export interface ApprovalIdentity {
  /** 当前用户是否该单据的发起人。 */
  isRequester: boolean
  /** 当前用户是否管理员（可决定他人单据）。 */
  canApprove: boolean
}

export function approvalChoices(
  status: string,
  identity: ApprovalIdentity,
): { approve: boolean; reject: boolean; execute: boolean } {
  const none = { approve: false, reject: false, execute: false }
  if (status === 'pending') {
    // 发起人等待管理员决定；管理员可批准/拒绝，但不能代替执行。
    if (identity.isRequester) return none
    if (identity.canApprove) return { approve: true, reject: true, execute: false }
    return none
  }
  if (status === 'approved' || status === 'executed') {
    // 执行只属于发起人。
    return { approve: false, reject: false, execute: identity.isRequester }
  }
  return none
}

export function approvalStatusLabel(status: string): string {
  const labels: Record<string, string> = {
    pending: '待处理',
    approved: '已批准，尚未执行',
    executed: '已执行',
    rejected: '已拒绝',
    expired: '已过期',
    revoked: '已撤销',
    cancelled: '已取消',
  }
  return labels[status] ?? status
}
