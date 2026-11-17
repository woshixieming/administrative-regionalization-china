export interface AdminUser { id: number; username: string; displayName: string; role: string; active: boolean; permissions: string[] }
export interface AdminRole { code: string; label: string; permissions: string[] }
export interface AdminSession { user: AdminUser; csrfToken: string; roles?: AdminRole[] }
export interface AdminOverview { currentVersion: string | null; versions: number; draftPatches: number; runningTasks: number; meta: { generatedAt: string; levels: Record<string, { label: string; count: number; displayCount?: number }> } | null }
export interface AdminPage<T> { items: T[]; total: number; page: number; pageSize: number; hasMore: boolean }
export interface AdminVersion { version: string; current: boolean; generatedAt: string; importedAt: string; levels: Record<string, { count: number; displayCount?: number }> }
export interface AdminPatch { id: string; status: string; createdById: number; applied?: boolean; record: { code: string; name: string; streetCode: string; source: string; reason: string; effectiveDate: string; createdBy: string; history: Array<{ by: string; reason: string; decision: string }> } }
export interface AdminTask { id: string; action: string; status: string; taskId?: string; stage?: string; processedRows?: number; createdAt?: string; startedAt?: string; finishedAt?: string; reason?: string }
export interface AdminAudit { id: number; actor: string; action: string; target: string; result: string; details: Record<string, unknown>; createdAt: string }
export type AdminRequest = <T>(path: string, body?: unknown, signal?: AbortSignal) => Promise<T>;

export class AdminError extends Error {
  constructor(message: string, public status: number) { super(message); }
}

export async function adminRequest<T>(path: string, csrf: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  if (!path.startsWith("/api/admin/")) throw new Error("维护请求地址无效");
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal?.addEventListener("abort", abort, { once: true });
  if (signal?.aborted) controller.abort();
  const timer = setTimeout(abort, 20000);
  try {
    const response = await fetch(path, {
      method: body === undefined ? "GET" : "POST", credentials: "same-origin", cache: "no-store", signal: controller.signal,
      headers: body === undefined ? {} : { "Content-Type": "application/json", ...(csrf ? { "X-CSRF-Token": csrf } : {}) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const result = await response.json();
    if (!response.ok) throw new AdminError(result.error ?? "维护请求失败，请稍后重试", response.status);
    return result as T;
  } catch (error) {
    if (controller.signal.aborted && !signal?.aborted) throw new Error("请求超时，请刷新确认操作结果后重试", { cause: error });
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}

export const STATUS_LABELS: Record<string, string> = { draft: "待审核", approved: "已通过", rejected: "已拒绝", queued: "等待执行", running: "执行中", succeeded: "已完成", failed: "失败", skipped: "已跳过", interrupted: "已中断", cancelled: "已取消", success: "成功", denied: "已拒绝" };
export const TASK_LABELS: Record<string, string> = { refresh: "刷新区划数据", "import-sql": "导入已准备数据", backup: "备份区划数据", restore: "恢复数据", "export-sql": "生成数据 SQL" };
export const STAGE_LABELS: Record<string, string> = { starting: "准备", fetch: "抓取", build: "构建", validate: "校验", export: "生成 SQL", import: "导入数据库", backup: "备份", restore: "恢复", finished: "完成" };
export function adminDate(value?: string | null) { return value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "—"; }
