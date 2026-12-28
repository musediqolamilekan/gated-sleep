# Database Security & Multi-Agent Isolation

This document describes the security model, identifier mapping, and Supabase
Row Level Security (RLS) plan for the Gated Sleep PostgreSQL persistence layer.

## 1. Multi-Agent Data Isolation

- Every top-level agent-owned table (`memory_snapshots`, `memory_revisions`,
  `evidence`, `update_requests`, `audit_events`) carries a non-null `agent_id`
  foreign key referencing `agents.agent_id` (`ON DELETE RESTRICT`).
- Child join/detail tables (`snapshot_memories`, `update_operations`) inherit
  ownership through their parent rows (`memory_snapshots` / `memory_revisions`
  and `update_requests`).
- Composite foreign keys harden cross-agent integrity directly in PostgreSQL:
  - `snapshot_memories(revision_id, memory_id)` → `memory_revisions(revision_id, memory_id)` prevents attaching a revision under a mismatched `memory_id`.
  - `audit_events(agent_id, request_id)` → `update_requests(agent_id, request_id)` prevents attaching an audit event for Agent A to a request owned by Agent B.
- **UUIDs are never treated as authorization.** Every query, mutation, and RLS
  policy must scope access by authenticated principal / agent ownership.

## 2. Row Level Security (RLS) Strategy for Supabase

The initial migration runs:

```sql
ALTER TABLE <table> ENABLE ROW LEVEL SECURITY;
```

on all 8 tables **with zero policies created**.

- This is **deny-by-default**: if tables live in Supabase's exposed `public`
  schema, `anon` and `authenticated` roles cannot read or write any rows.
- No permissive policies (e.g., `USING (true)`) are defined.
- No Supabase `service_role` key is placed in application configuration; direct
  PostgreSQL access uses `DATABASE_URL` (`postgresql+psycopg://...`).

### When exposing access via Supabase APIs or a non-owner application role

1. **Direct Postgres backend role (transaction-scoped GUC):**
   - Connect with a dedicated non-superuser role (no `BYPASSRLS`), and consider
     `ALTER TABLE <table> FORCE ROW LEVEL SECURITY;` for defense in depth.
   - Set the agent context inside each transaction:
     `SELECT set_config('app.current_agent_id', :agent_id, true);`
   - Scope policies with:
     - `agents`, `memory_snapshots`, `memory_revisions`, `evidence`, `update_requests`, `audit_events`:
       `USING (agent_id = NULLIF(current_setting('app.current_agent_id', true), '')::uuid)`
       (and matching `WITH CHECK` on `INSERT`/`UPDATE`).
     - `snapshot_memories`:
       `EXISTS` check joining `memory_snapshots` (and `memory_revisions`) so both
       the snapshot and the revision belong to `app.current_agent_id`.
     - `update_operations`:
       `EXISTS` check against `update_requests` matching `app.current_agent_id`.
2. **Supabase Data API / JWT-based access:**
   - Do **not** authorize from `user_metadata` (user-editable). Use server-managed
     `app_metadata` claims or an ownership mapping table keyed by `(select auth.uid())`.
   - Always specify the target role explicitly (`TO authenticated`), never the
     deprecated `auth.role()` helper.
   - Combine `TO authenticated` with an ownership predicate in `USING` (and
     `WITH CHECK` for `INSERT`/`UPDATE`).
   - Grant only the minimum privileges needed; keep tables unexposed in the Data
     API if all access goes through the Python service.
3. **Views and functions:**
   - Any future view must use `WITH (security_invoker = true)` so it respects RLS.
   - Avoid `SECURITY DEFINER` functions in exposed schemas; prefer `SECURITY INVOKER`.
4. **Historical preservation:**
   - `memory_revisions` and `audit_events` are designed to be append-only. Do not
     grant `UPDATE`/`DELETE` on them to runtime application roles once the
     repository layer is added (or enforce with a `BEFORE UPDATE OR DELETE` trigger
     in a follow-up migration).

## 3. Identifier Compatibility (Domain Strings vs PostgreSQL UUIDs)

Existing domain models (`gated_sleep.models`) accept arbitrary non-empty strings
such as `"agent-001"` or `"memory-001"`. PostgreSQL uses native `UUID` columns
for primary keys and identifier columns (`agent_id`, `snapshot_id`, `revision_id`,
`memory_id`, `supersedes_memory_id`, `evidence_id`, `request_id`, `update_id`,
`target_memory_id`, `new_memory_id`, `event_id`).

When implementing the repository layer, choose one of:
- Require UUID strings at the API boundary, **or**
- Deterministically map legacy domain strings to UUIDs using `uuid.uuid5` with a
  fixed project namespace while validating collisions/round-tripping explicitly.

## 4. Supabase Connection Pooling Note

- **Direct / Session pooler (port `5432`):** default `create_db_engine(...)` works
  as-is.
- **Transaction pooler (port `6543`):** pass `prepare_threshold=0` to
  `create_db_engine(...)` so Psycopg 3 disables server-side prepared statements.
- For serverless or multi-worker deployments, size SQLAlchemy's connection pool
  conservatively and rely on the Supabase pooler (`pool_pre_ping=True` is already
  enabled by default).
