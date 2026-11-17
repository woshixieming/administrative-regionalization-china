"use client";

import { FormEvent, ReactNode, useCallback, useEffect, useRef, useState } from "react";
import AdminDialog, { type AdminDialogAction } from "./AdminDialog";
import { adminDate, adminRequest, AdminError, STATUS_LABELS, STAGE_LABELS, TASK_LABELS,
  type AdminAudit, type AdminOverview, type AdminPage, type AdminPatch, type AdminRole, type AdminSession, type AdminTask, type AdminUser, type AdminVersion } from "@/lib/admin";

const TABS = [
  { id: "overview", label: "维护总览", permission: "versions.read" },
  { id: "versions", label: "数据版本", permission: "versions.read" },
  { id: "tasks", label: "维护任务", permission: "tasks.read" },
  { id: "patches", label: "人工修订", permission: "patches.read" },
  { id: "audit", label: "操作审计", permission: "audit.read" },
  { id: "users", label: "账号权限", permission: "users.manage" },
] as const;
type Tab = typeof TABS[number]["id"];
type TaskPage = AdminPage<AdminTask> & { cliTasks: AdminTask[] };
interface Resources { versions?: AdminPage<AdminVersion>; tasks?: TaskPage; patches?: AdminPage<AdminPatch>; audit?: AdminPage<AdminAudit>; users?: AdminPage<AdminUser> }
const AUDIT_LABELS: Record<string, string> = { "auth.login": "登录", "auth.logout": "退出登录", "auth.login_failed": "登录失败", "auth.password_changed": "修改密码", "user.create": "创建账号", "user.update": "调整账号权限", "user.password_reset": "重置密码", "version.activate": "切换数据版本", "patch.create": "创建修订", "patch.review": "审核修订", "task.requested": "发起维护任务", "task.started": "开始维护任务", "task.finished": "维护任务结束", "task.interrupted": "维护任务中断", "operation.denied": "拒绝越权操作", "operation.failed": "操作未完成", "bootstrap.user_create": "初始化账号" };

function Table({ headers, rows }: { headers: string[]; rows: ReactNode[] }) {
  return <div className="admin-table-scroll"><table><thead><tr>{headers.map((label) => <th key={label}>{label}</th>)}</tr></thead><tbody>{rows.length ? rows : <tr><td colSpan={headers.length} className="admin-empty">暂无记录</td></tr>}</tbody></table></div>;
}

function Status({ value }: { value: string }) { return <span className={`admin-status status-${value}`}>{STATUS_LABELS[value] ?? value}</span>; }

export default function AdminConsole() {
  const [user, setUser] = useState<AdminUser | null>(null);
  const [roles, setRoles] = useState<AdminRole[]>([]);
  const [booting, setBooting] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [loginBusy, setLoginBusy] = useState(false);
  const [loginError, setLoginError] = useState("");
  const [tab, setTab] = useState<Tab>("overview");
  const [overview, setOverview] = useState<AdminOverview | null>(null);
  const [data, setData] = useState<Resources>({});
  const [page, setPage] = useState(1);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [dialog, setDialog] = useState<AdminDialogAction | null>(null);
  const csrf = useRef("");

  const call = useCallback(async <T,>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> => {
    try { return await adminRequest<T>(path, csrf.current, body, signal); }
    catch (err) {
      if (err instanceof AdminError && err.status === 401) { csrf.current = ""; setUser(null); setDialog(null); setData({}); setTab("overview"); setPage(1); }
      throw err;
    }
  }, []);
  const loadSession = useCallback(async (signal?: AbortSignal) => {
    if (window.location.protocol !== "https:" && !["127.0.0.1", "localhost", "[::1]"].includes(window.location.hostname)) {
      setUnavailable(true); setLoginError("请通过 HTTPS 访问维护后台"); setBooting(false); return;
    }
    try {
      const result = await adminRequest<AdminSession>("/api/admin/session", "", undefined, signal);
      if (signal?.aborted) return;
      csrf.current = result.csrfToken; setRoles(result.roles ?? []); setUser(result.user); setUnavailable(false); setLoginError("");
      setData({}); setOverview(null); setTab("overview"); setPage(1); setNotice(""); setError("");
    } catch (err) {
      if (signal?.aborted) return;
      if (!(err instanceof AdminError && err.status === 401)) { setUnavailable(true); setLoginError(err instanceof Error ? err.message : "维护服务暂不可用"); }
    } finally { if (!signal?.aborted) setBooting(false); }
  }, []);

  useEffect(() => {
    const abort = new AbortController(); void loadSession(abort.signal);
    return () => abort.abort();
  }, [loadSession]);

  useEffect(() => {
    if (!user || tab === "tasks") return;
    const abort = new AbortController();
    call<AdminOverview>("/api/admin/overview", undefined, abort.signal)
      .then((value) => { if (!abort.signal.aborted) setOverview(value); })
      .catch((err) => { if (!abort.signal.aborted) setError(err instanceof Error ? err.message : "读取总览失败"); });
    return () => abort.abort();
  }, [user, revision, tab, call]);

  useEffect(() => {
    if (!user || tab === "overview" || !user.permissions.includes(TABS.find((item) => item.id === tab)!.permission)) return;
    const abort = new AbortController(); let timer: ReturnType<typeof setTimeout>;
    async function load() {
      setLoading(true); setError("");
      try {
        const [value, info] = await Promise.all([
          call(`/api/admin/${tab}?page=${page}&pageSize=20`, undefined, abort.signal),
          tab === "tasks" ? call<AdminOverview>("/api/admin/overview", undefined, abort.signal) : Promise.resolve(null),
        ]);
        if (!abort.signal.aborted) { setData((old) => ({ ...old, [tab]: value })); if (info) setOverview(info); }
      } catch (err) {
        if (!abort.signal.aborted) setError(err instanceof Error ? err.message : "读取记录失败");
      } finally {
        if (!abort.signal.aborted) { setLoading(false); if (tab === "tasks") timer = setTimeout(load, 5000); }
      }
    }
    void load();
    return () => { abort.abort(); clearTimeout(timer); };
  }, [user, tab, page, revision, call]);

  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); const form = event.currentTarget; const fields = new FormData(form);
    setLoginBusy(true); setLoginError("");
    try {
      await adminRequest("/api/admin/login", "", { username: fields.get("username"), password: fields.get("password") });
      form.reset(); await loadSession();
    } catch (err) { setLoginError(err instanceof Error ? err.message : "登录失败，请重试"); }
    finally { setLoginBusy(false); }
  }

  async function logout() {
    try { await call("/api/admin/logout", {}); csrf.current = ""; setUser(null); setData({}); setDialog(null); setTab("overview"); setPage(1); setNotice(""); }
    catch (err) { setError(err instanceof Error ? err.message : "退出未完成，请重试"); }
  }

  const allowed = (permission: string) => !!user?.permissions.includes(permission);
  const roleLabel = (code: string) => roles.find((role) => role.code === code)?.label ?? code;
  const currentVersion = overview?.currentVersion ?? "";
  const listing = tab === "overview" ? undefined : data[tab];
  const rows = overview?.meta ? Object.values(overview.meta.levels).reduce((sum, info) => sum + (info.displayCount ?? info.count), 0) : 0;

  const taskTable = (tasks: AdminTask[]) => <Table headers={["任务", "状态 / 阶段", "时间", "说明", ...(allowed("tasks.logs") ? ["操作"] : [])]} rows={tasks.map((task) => <tr key={task.id}>
    <td><strong>{TASK_LABELS[task.action] ?? task.action}</strong><small className="admin-code">{task.id.slice(0, 12)}</small></td>
    <td><Status value={task.status} /><small>{task.stage ? STAGE_LABELS[task.stage] ?? task.stage : "—"}{task.processedRows ? ` · ${task.processedRows.toLocaleString("zh-CN")} 条` : ""}</small></td>
    <td>{adminDate(task.createdAt ?? task.startedAt)}<small>{task.finishedAt ? `完成于 ${adminDate(task.finishedAt)}` : ""}</small></td>
    <td>{task.reason || "—"}</td>{allowed("tasks.logs") && <td><button type="button" className="text-button" onClick={() => setDialog({ kind: "logs", task })}>查看日志</button></td>}
  </tr>)} />;

  return <main className="admin-page">
    <header className="page-header admin-header"><div className="page-brand"><span className="brand-mark" aria-hidden="true">舆图</span><div><h1>维护后台</h1><p>数据版本、维护任务与修订审核</p></div></div><div className="admin-header-actions"><a href="/">返回区划查询</a>{user && <><span>{user.displayName} · {roleLabel(user.role)}</span><button type="button" className="text-button" onClick={() => setDialog({ kind: "password" })}>修改密码</button><button type="button" className="secondary-button" onClick={() => void logout()}>退出登录</button></>}</div></header>
    {booting ? <p role="status" className="admin-empty">正在检查会话…</p> : !user ? <section className="admin-login">
      <h2>登录维护后台</h2><p>使用部署管理员分配的账号登录。账号权限决定可查看和执行的操作。</p>
      <form method="post" onSubmit={login}><label>用户名<input name="username" required autoComplete="username" autoCapitalize="none" maxLength={32} disabled={unavailable} /></label><label>密码<input type="password" name="password" required autoComplete="current-password" maxLength={128} disabled={unavailable} /></label>{loginError && <p role="alert" className="feature-error">{loginError}</p>}<button type="submit" className="primary-button" disabled={loginBusy || unavailable}>{loginBusy ? "正在登录…" : "登录"}</button>{unavailable && <button type="button" className="secondary-button" onClick={() => void loadSession()}>重新检测</button>}</form>
    </section> : <div className="admin-shell">
      <aside className="admin-sidebar"><nav aria-label="维护功能">{TABS.filter((item) => allowed(item.permission)).map((item) => <button key={item.id} type="button" aria-current={tab === item.id ? "page" : undefined} onClick={() => { setTab(item.id); setPage(1); setError(""); setNotice(""); }}>{item.label}</button>)}</nav><div className="admin-sidebar-note">当前数据版本<span className="admin-code">{currentVersion ? currentVersion.slice(0, 12) : "尚未导入"}</span><p>查询与导出保留版本一致性。</p></div></aside>
      <section className="admin-content" aria-label={TABS.find((item) => item.id === tab)?.label}>
        <div className="admin-section-heading"><div><h2>{TABS.find((item) => item.id === tab)?.label}</h2><p>{tab === "overview" ? "查看当前数据与待处理事项" : tab === "versions" ? "切换仅影响新打开的查询页面" : tab === "tasks" ? "维护在后台执行，列表每 5 秒刷新" : tab === "patches" ? "审核通过后随数据刷新发布" : tab === "users" ? "按职责分配权限，账号变更会使已有会话失效" : "记录账号、数据版本和维护操作结果"}</p></div><button type="button" className="secondary-button" disabled={loading} onClick={() => setRevision((n) => n + 1)}>刷新记录</button></div>
        {error && <p role="alert" className="feature-error">{error}</p>}{notice && <p role="status" className="admin-notice">{notice}</p>}{loading && <p role="status" className="admin-hint">正在读取记录…</p>}
        {tab === "overview" && <><div className="admin-stats">{[["区划展示记录", rows], ["已导入版本", overview?.versions ?? 0], ["待审核修订", overview?.draftPatches ?? 0], ["维护中任务", overview?.runningTasks ?? 0]].map(([label, value]) => <div key={label}><span>{label}</span><strong>{Number(value).toLocaleString("zh-CN")}</strong></div>)}</div><div className="admin-panel"><h3>当前数据</h3><dl className="admin-overview"><dt>数据版本</dt><dd className="admin-code">{currentVersion || "尚未导入"}</dd><dt>生成时间</dt><dd>{overview?.meta?.generatedAt ?? "—"}</dd><dt>我的权限</dt><dd>{roleLabel(user.role)}</dd></dl><p className="admin-hint">历史补层和显示容器单独标记。人工修订不覆盖原始冻结基线，审核通过后需刷新数据才能发布。</p></div></>}
        {tab === "versions" && <Table headers={["数据版本", "生成时间", "导入时间", "展示记录", ...(allowed("versions.activate") ? ["操作"] : [])]} rows={(data.versions?.items ?? []).map((version) => <tr key={version.version}><td><span className="admin-code" title={version.version}>{version.version.slice(0, 12)}</span>{version.current && <span className="admin-status status-succeeded">当前</span>}</td><td>{version.generatedAt}</td><td>{adminDate(version.importedAt)}</td><td>{Object.values(version.levels).reduce((sum, info) => sum + (info.displayCount ?? info.count), 0).toLocaleString("zh-CN")}</td>{allowed("versions.activate") && <td><button type="button" className="text-button" disabled={version.current || !currentVersion || loading} onClick={() => setDialog({ kind: "version", version: version.version, currentVersion })}>切换到此版本</button></td>}</tr>)} />}
        {tab === "tasks" && <>{allowed("tasks.run") && <div className="admin-actions">{["refresh", "import-sql", "backup"].map((action) => <button type="button" key={action} className="secondary-button" disabled={action === "backup" && !currentVersion} onClick={() => setDialog({ kind: "task", action })}>{TASK_LABELS[action]}</button>)}</div>}{taskTable(data.tasks?.items ?? [])}{!!data.tasks?.cliTasks.length && <><h3 className="admin-subheading">命令行维护记录</h3>{taskTable(data.tasks.cliTasks)}</>}</>}
        {tab === "patches" && <>{allowed("patches.create") && <div className="admin-actions"><button type="button" className="primary-button" disabled={!currentVersion} onClick={() => setDialog({ kind: "patch", currentVersion })}>创建修订</button></div>}<Table headers={["村级记录", "修订内容", "生效日期", "状态", "创建人", ...(allowed("patches.review") ? ["操作"] : [])]} rows={(data.patches?.items ?? []).map((patch) => <tr key={patch.id}><td><span className="admin-code">{patch.record.code}</span><a href={patch.record.source} target="_blank" rel="noopener noreferrer">查看依据</a></td><td>{patch.record.name || "调整所属乡级"}<small>{patch.record.streetCode || patch.record.reason}</small></td><td>{patch.record.effectiveDate}</td><td><Status value={patch.status} />{patch.status === "approved" && <small>{patch.applied ? "当前版本已应用" : "当前版本尚未应用"}</small>}</td><td>{patch.record.createdBy}</td>{allowed("patches.review") && <td><button type="button" className="text-button" disabled={patch.status !== "draft" || patch.createdById === user.id || !currentVersion} title={patch.createdById === user.id ? "需其他审核人员处理" : undefined} onClick={() => setDialog({ kind: "review", patch, currentVersion })}>审核</button></td>}</tr>)} /></>}
        {tab === "users" && <><div className="admin-actions"><button type="button" className="primary-button" onClick={() => setDialog({ kind: "user" })}>创建账号</button></div><Table headers={["账号", "显示名称", "角色", "状态", "操作"]} rows={(data.users?.items ?? []).map((account) => <tr key={account.id}><td>{account.username}</td><td>{account.displayName}</td><td>{roleLabel(account.role)}</td><td>{account.active ? "启用" : "停用"}</td><td><button type="button" className="text-button" onClick={() => setDialog({ kind: "user", user: account })}>编辑</button><button type="button" className="text-button" onClick={() => setDialog({ kind: "reset", user: account })}>重置密码</button></td></tr>)} /><div className="admin-role-guide">{roles.map((role) => <p key={role.code}><strong>{role.label}</strong><span>{role.code === "admin" ? "管理账号、审计与全部维护操作" : role.code === "operator" ? "执行维护、切换版本与审核他人修订" : role.code === "editor" ? "查看数据并创建修订" : "查看版本、任务与修订"}</span></p>)}</div></>}
        {tab === "audit" && <Table headers={["时间", "操作人", "操作", "目标", "结果"]} rows={(data.audit?.items ?? []).map((event) => <tr key={event.id}><td>{adminDate(event.createdAt)}</td><td>{event.actor}</td><td>{AUDIT_LABELS[event.action] ?? event.action}</td><td className="admin-code" title={event.target}>{event.target ? event.target.slice(0, 24) : "—"}</td><td><Status value={event.result} /></td></tr>)} />}
        {listing && <div className="result-pagination admin-pagination"><span>共 {listing.total} 条 · 第 {page} 页</span><button type="button" className="secondary-button" disabled={page <= 1 || loading} onClick={() => setPage((n) => n - 1)}>上一页</button><button type="button" className="secondary-button" disabled={!listing.hasMore || loading} onClick={() => setPage((n) => n + 1)}>下一页</button></div>}
      </section>
    </div>}
    {dialog && <AdminDialog action={dialog} roles={roles} request={call} onClose={() => setDialog(null)} onSaved={(result) => { const kind = dialog.kind; setDialog(null); if (result.loginRequired) { csrf.current = ""; setUser(null); setData({}); return; } setRevision((n) => n + 1); setNotice(result.requestId ? "任务已受理，请在列表中查看执行结果。" : "操作已保存。"); if (kind === "task") { setTab("tasks"); setPage(1); } }} />}
  </main>;
}
