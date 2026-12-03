import { casePath, type Api } from '../../api'

export async function uploadPacket(
  api: Api,
  file: File,
  presigned: boolean,
  context: Record<string, string> = {},
  caseId?: string,
): Promise<{ id: string }> {
  if (presigned) {
    const buffer = await file.arrayBuffer()
    const digest = await crypto.subtle.digest('SHA-256', buffer)
    const sha256 = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
    const content_type = file.type || (file.name.toLowerCase().endsWith('.png') ? 'image/png' : 'application/pdf')
    const signed = await api.post<{ url: string; key: string; headers: Record<string, string> }>('/uploads/presign', {
      sha256,
      content_type,
      filename: file.name,
    })
    const put = await fetch(signed.url, { method: 'PUT', headers: signed.headers, body: buffer })
    if (!put.ok) throw new Error(`Direct S3 upload failed (${put.status}).`)
    const packet = { blob_key: signed.key, filename: file.name }
    return caseId
      ? api.post(`${casePath(caseId)}/attach-s3`, packet)
      : api.post('/cases/from-s3', { ...packet, ...context })
  }

  const form = new FormData()
  form.append('file', file)
  for (const [name, value] of Object.entries(context)) {
    if (value) form.append(name, value)
  }
  return api.post(caseId ? `${casePath(caseId)}/attach` : '/cases', form)
}
