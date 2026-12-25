import { describe, expect, it } from 'vitest'

import { approvalChoices, visibleApprovals } from './state'

describe('approval inbox state', () => {
  it('keeps the same open item and hides finished ones from the chat strip', () => {
    const rows = [
      { id: 'same', status: 'pending' },
      { id: 'done', status: 'rejected' },
    ]
    expect(visibleApprovals(rows, true).map((row) => row.id)).toEqual(['same'])
    expect(visibleApprovals(rows, false)).toEqual(rows)
  })

  it('separates requester and admin choices', () => {
    const requester = { isRequester: true, canApprove: false }
    const admin = { isRequester: false, canApprove: true }
    const member = { isRequester: false, canApprove: false }
    // 发起人待审批时不能自批，等待管理员。
    expect(approvalChoices('pending', requester)).toEqual({ approve: false, reject: false, execute: false })
    // 管理员可批准/拒绝他人单据，但不能代替执行。
    expect(approvalChoices('pending', admin)).toEqual({ approve: true, reject: true, execute: false })
    expect(approvalChoices('pending', member)).toEqual({ approve: false, reject: false, execute: false })
    // 执行只属于发起人。
    expect(approvalChoices('approved', requester)).toEqual({ approve: false, reject: false, execute: true })
    expect(approvalChoices('approved', admin)).toEqual({ approve: false, reject: false, execute: false })
    expect(approvalChoices('executed', requester)).toEqual({ approve: false, reject: false, execute: true })
    expect(approvalChoices('rejected', requester)).toEqual({ approve: false, reject: false, execute: false })
    expect(approvalChoices('expired', admin)).toEqual({ approve: false, reject: false, execute: false })
    expect(approvalChoices('revoked', requester)).toEqual({ approve: false, reject: false, execute: false })
  })
})
