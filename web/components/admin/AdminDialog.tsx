"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import type { AdminPatch, AdminRequest, AdminRole, AdminUser } from "@/lib/admin";
import { TASK_LABELS } from "@/lib/admin";

export type AdminDialogAction =
  | { kind: "task"; action: string }
  | { kind: "version"; version: string; currentVersion: string }
  | { kind: "patch"; currentVersion: string }
  | { kind: "review"; patch: AdminPatch; currentVersion: string }
  | { kind: "user"; user?: AdminUser }
  | { kind: "reset"; user: AdminUser }
  | { kind: "password" }
  | { kind: "logs"; task: { id: string } };

const TITLES = { task: "确认维护任务", version: "切换当前版本", patch: "创建村级修订", review: "审核村级修订", user: "维护账号", reset: "重置账号密码", password: "修改我的密码", logs: "任务日志" };

export default function AdminDialog({ action, roles, request, onClose, onSaved }: {
  action: AdminDialogAction; roles: AdminRole[]; request: AdminRequest; onClose: () => void; onSaved: (result: { loginRequired?: boolean; requestId?: string }) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const controller = useRef<AbortController | null>(null);
  const requestId = useRef("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [lines, setLines] = useState<string[] | null>(null);
  useEffect(() => {
    dialog.current?.showModal();
    return () => controller.current?.abort();
  }, []);
  useEffect(() => {
    if (action.kind !== "logs") return;
    const abort = new AbortController();
    request<{ lines: string[] }>(`/api/admin/tasks/${action.task.id}/logs`, undefined, abort.signal)
      .then((result) => { if (!abort.signal.aborted) setLines(result.lines); })
      .catch((err) => { if (!abort.signal.aborted) setError(err instanceof Error ? err.message : "读取日志失败"); });
    return () => abort.abort();
  }, [action, request]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const value = (name: string) => String(fields.get(name) ?? "");
    if ((action.kind === "user" && !action.user || action.kind === "reset" || action.kind === "password") && value(action.kind === "user" ? "password" : "newPassword") !== value("confirmPassword")) {
      setError("两次输入的密码不一致"); return;
    }
    let path: string, body: unknown;
    if (action.kind === "task") {
      if (!requestId.current) requestId.current = crypto.randomUUID().replaceAll("-", "");
      path = "/api/admin/tasks";
      body = { action: action.action, requestId: requestId.current, ...(action.action === "refresh" ? { skipFetch: fields.has("skipFetch") } : {}) };
    } else if (action.kind === "version") {
      path = "/api/admin/versions/activate"; body = { version: action.version, expectedVersion: action.currentVersion };
    } else if (action.kind === "patch") {
      path = "/api/admin/patches";
      body = { code: value("code"), name: value("name"), streetCode: value("streetCode"), source: value("source"), reason: value("reason"), effectiveDate: value("effectiveDate"), expectedVersion: action.currentVersion };
    } else if (action.kind === "review") {
      path = `/api/admin/patches/${action.patch.id}/review`;
      body = { decision: value("decision"), reason: value("reason"), expectedVersion: action.currentVersion };
    } else if (action.kind === "user") {
      path = action.user ? `/api/admin/users/${action.user.id}` : "/api/admin/users";
      body = action.user ? { displayName: value("displayName"), role: value("role"), active: fields.has("active") }
        : { username: value("username"), displayName: value("displayName"), role: value("role"), password: value("password") };
    } else if (action.kind === "reset") {
      path = `/api/admin/users/${action.user.id}/password`; body = { newPassword: value("newPassword") };
    } else if (action.kind === "password") {
      path = "/api/admin/account/password"; body = { currentPassword: value("currentPassword"), newPassword: value("newPassword") };
    } else return;
    const abort = new AbortController(); controller.current = abort;
    setBusy(true); setError("");
    try {
      const result = await request<{ loginRequired?: boolean; requestId?: string }>(path, body, abort.signal);
      form.reset(); onSaved(result);
    } catch (err) {
      if (!abort.signal.aborted) setError(err instanceof Error ? err.message : "操作失败，请重试");
    } finally { if (!abort.signal.aborted) setBusy(false); }
  }

  return <dialog ref={dialog} className="admin-dialog" aria-labelledby="admin-dialog-title" onCancel={(event) => { if (busy) event.preventDefault(); else onClose(); }} onClose={onClose}>
    <form method="post" onSubmit={submit}>
      <div className="admin-dialog-heading"><h2 id="admin-dialog-title">{TITLES[action.kind]}</h2><button type="button" className="text-button" aria-label="关闭对话框" disabled={busy} onClick={onClose}>关闭</button></div>
      {action.kind === "task" && <><p>即将执行：<strong>{TASK_LABELS[action.action]}</strong>。任务在后台运行，结果和进度可在“维护任务”中查看。</p>{action.action === "refresh" && <label className="admin-check"><input type="checkbox" name="skipFetch" />使用已有原始数据重建，跳过联网抓取</label>}</>}
      {action.kind === "version" && <><p>切换影响新打开页面使用的数据。已经打开的页面继续使用原版本。</p><dl className="admin-version-diff"><dt>当前版本</dt><dd>{action.currentVersion}</dd><dt>目标版本</dt><dd>{action.version}</dd></dl></>}
      {action.kind === "patch" && <div className="admin-form-grid">
        <label>村级代码<input name="code" required minLength={12} maxLength={12} inputMode="numeric" /></label>
        <label>新名称<input name="name" maxLength={200} placeholder="仅更名时填写" /></label>
        <label>新父乡级代码<input name="streetCode" maxLength={12} inputMode="numeric" placeholder="调整所属乡级时填写" /></label>
        <label>生效日期<input type="date" name="effectiveDate" required /></label>
        <label className="admin-wide">公开依据链接<input type="url" name="source" required maxLength={2000} placeholder="公开批复或公告链接" /></label>
        <label className="admin-wide">修订说明<textarea name="reason" required maxLength={1000} rows={3} /></label>
        <p className="admin-wide admin-hint">至少填写新名称或新父乡级。只支持既有村级记录及同省调整；提交后需由其他审核人员处理。</p>
      </div>}
      {action.kind === "review" && <><p><strong>{action.patch.record.code} · {action.patch.record.name || "调整所属乡级"}</strong></p><p>{action.patch.record.reason}</p><a href={action.patch.record.source} target="_blank" rel="noopener noreferrer">查看公开依据</a><label>审核决定<select name="decision"><option value="approved">通过</option><option value="rejected">拒绝</option></select></label><label>审核说明<textarea name="reason" required maxLength={1000} rows={3} /></label><p className="admin-hint">审核通过后，在数据刷新时发布；审核结果不直接改写当前区划版本。</p></>}
      {action.kind === "user" && <>
        {!action.user && <label>用户名<input name="username" autoComplete="off" required minLength={3} maxLength={32} placeholder="小写字母开头，可用数字、点、下划线和短横线" /></label>}
        <label>显示名称<input name="displayName" required maxLength={40} defaultValue={action.user?.displayName} /></label>
        <label>角色<select name="role" defaultValue={action.user?.role ?? "viewer"}>{roles.map((role) => <option key={role.code} value={role.code}>{role.label}</option>)}</select></label>
        {action.user ? <label className="admin-check"><input type="checkbox" name="active" defaultChecked={action.user.active} />启用账号</label> : <><label>初始密码<input type="password" name="password" required minLength={12} maxLength={128} autoComplete="new-password" /></label><label>确认初始密码<input type="password" name="confirmPassword" required maxLength={128} autoComplete="new-password" /></label></>}
        <p className="admin-hint">角色或启用状态改变后，该账号的已有会话会失效。系统必须保留至少一个启用的管理员。</p>
      </>}
      {action.kind === "reset" && <><p>重置 <strong>{action.user.displayName}</strong> 的密码，并使其已有会话失效。</p><label>新密码<input type="password" name="newPassword" required minLength={12} maxLength={128} autoComplete="new-password" /></label><label>确认新密码<input type="password" name="confirmPassword" required maxLength={128} autoComplete="new-password" /></label></>}
      {action.kind === "password" && <><label>当前密码<input type="password" name="currentPassword" required maxLength={128} autoComplete="current-password" /></label><label>新密码<input type="password" name="newPassword" required minLength={12} maxLength={128} autoComplete="new-password" /></label><label>确认新密码<input type="password" name="confirmPassword" required maxLength={128} autoComplete="new-password" /></label><p className="admin-hint">修改后需要重新登录。</p></>}
      {action.kind === "logs" && <pre className="admin-log">{lines === null ? "读取日志中…" : lines.length ? lines.join("\n") : "当前任务暂无可显示日志"}</pre>}
      {error && <p className="feature-error" role="alert">{error}</p>}
      <div className="admin-dialog-actions"><button type="button" className="secondary-button" disabled={busy} onClick={onClose}>{action.kind === "logs" ? "关闭" : "取消"}</button>{action.kind !== "logs" && <button type="submit" className={action.kind === "version" || action.kind === "reset" ? "primary-button admin-danger" : "primary-button"} disabled={busy}>{busy ? "正在提交…" : action.kind === "task" ? "确认执行" : action.kind === "version" ? "确认切换" : "提交"}</button>}</div>
    </form>
  </dialog>;
}
