import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult, RecoveryResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}?${query}`)
  if (!response.ok) throw new Error('业务数据读取失败')
  return await response.json()
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

// ===== 同步失败恢复：发运批受理、同批重试、凭证找回与回滚协同 =====

export async function openRecoveryBatch(
  integrationId: number,
  observations: Array<Record<string, unknown>>,
  level = 'L4',
): Promise<RecoveryResult> {
  const response = await request('/api/recovery/batches', {
    method: 'POST',
    body: JSON.stringify({ integration_id: integrationId, level, observations }),
  })
  return await response.json()
}

export async function submitRecoveryObservation(
  recoveryToken: string,
  observationId: string | number,
  payload: Record<string, unknown>,
  interrupt = false,
): Promise<RecoveryResult> {
  const response = await request(`/api/recovery/batches/by-token/${recoveryToken}/observations`, {
    method: 'POST',
    body: JSON.stringify({ observation_id: observationId, payload, interrupt }),
  })
  return await response.json()
}

export async function retryRecoveryBatch(recoveryToken: string): Promise<RecoveryResult> {
  const response = await request(`/api/recovery/batches/by-token/${recoveryToken}/retry`, {
    method: 'POST',
  })
  return await response.json()
}

export async function recoverByToken(recoveryToken: string): Promise<RecoveryResult> {
  const response = await request(`/api/recovery/batches/by-token/${recoveryToken}`)
  return await response.json()
}

export async function resumeRecoverySync(recoveryToken: string): Promise<RecoveryResult> {
  const response = await request(`/api/recovery/batches/by-token/${recoveryToken}/resume`, {
    method: 'POST',
  })
  return await response.json()
}

export async function beginIntegrationRollback(
  integrationId: number,
  reason = '负责人发起回滚下线',
): Promise<RecoveryResult> {
  const response = await request(`/api/recovery/integrations/${integrationId}/rollback`, {
    method: 'POST',
    body: JSON.stringify({ reason }),
  })
  return await response.json()
}

export async function completeIntegrationRollback(
  integrationId: number,
  replacementId?: number,
): Promise<RecoveryResult> {
  const response = await request(`/api/recovery/integrations/${integrationId}/rollback/complete`, {
    method: 'POST',
    body: JSON.stringify({ replacement_id: replacementId ?? null }),
  })
  return await response.json()
}

export async function fetchReplacementStatus(replacementId: number): Promise<RecoveryResult> {
  const response = await request(`/api/recovery/integrations/${replacementId}/replacement-status`)
  return await response.json()
}

export async function listRecoveryBatches(integrationId?: number): Promise<RecoveryResult> {
  const suffix = integrationId === undefined ? '' : `?integration_id=${integrationId}`
  const response = await request(`/api/recovery/batches${suffix}`)
  return await response.json()
}
