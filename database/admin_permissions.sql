-- 由迁移账号执行。divisions_owner 应替换为实际的项目维护 PostgreSQL 角色。
-- 不向公开查询账号授权；这些权限也不等同于网页中的 admin/operator 等角色。
GRANT USAGE ON SCHEMA divisions_admin TO divisions_owner;
GRANT SELECT ON divisions_admin.migrations TO divisions_owner;
GRANT SELECT, INSERT, UPDATE ON divisions_admin.users, divisions_admin.patches, divisions_admin.task_requests TO divisions_owner;
GRANT SELECT, INSERT, DELETE ON divisions_admin.sessions TO divisions_owner;
GRANT SELECT, INSERT, UPDATE, DELETE ON divisions_admin.login_limits TO divisions_owner;
GRANT SELECT, INSERT ON divisions_admin.audit TO divisions_owner;
GRANT USAGE, SELECT ON SEQUENCE divisions_admin.users_id_seq, divisions_admin.audit_id_seq TO divisions_owner;
GRANT USAGE ON SCHEMA divisions TO divisions_owner;
GRANT SELECT ON divisions.datasets, divisions.regions, divisions.documents, divisions.current_dataset TO divisions_owner;
GRANT UPDATE ON divisions.current_dataset TO divisions_owner;
-- 全量 SQL 导入还需要原项目导入账号的表所有权和相应建表权限。
