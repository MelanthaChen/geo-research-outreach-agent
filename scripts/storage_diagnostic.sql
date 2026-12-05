-- Read-only PostgreSQL storage estimate. Run with:
-- psql -X -v ON_ERROR_STOP=1 --dbname "$DATABASE_URL" -f scripts/storage_diagnostic.sql
-- n_live_tup is an estimate and is not refreshed here; this command performs no writes.
WITH relations AS (
    SELECT s.schemaname AS schema_name,
           s.relname AS table_name,
           s.n_live_tup::bigint AS estimated_rows,
           pg_relation_size(s.relid) AS heap_bytes,
           pg_indexes_size(s.relid) AS index_bytes,
           CASE WHEN c.reltoastrelid = 0 THEN 0
                ELSE pg_total_relation_size(c.reltoastrelid) END AS toast_bytes,
           pg_total_relation_size(s.relid) AS total_bytes
    FROM pg_stat_user_tables s
    JOIN pg_class c ON c.oid = s.relid
), ranked AS (
    SELECT *, sum(total_bytes) OVER () AS user_table_bytes
    FROM relations
)
SELECT schema_name,
       table_name,
       estimated_rows,
       round((heap_bytes / 1048576.0)::numeric, 2) AS heap_mib,
       round((index_bytes / 1048576.0)::numeric, 2) AS index_mib,
       round((toast_bytes / 1048576.0)::numeric, 2) AS toast_mib,
       round((total_bytes / 1048576.0)::numeric, 2) AS total_mib,
       round((100.0 * total_bytes / NULLIF(user_table_bytes, 0))::numeric, 2) AS pct_user_tables,
       round((total_bytes::numeric / NULLIF(estimated_rows, 0)), 1) AS bytes_per_estimated_row
FROM ranked
ORDER BY total_bytes DESC, schema_name, table_name;

SELECT current_database() AS database_name,
       pg_size_pretty(pg_database_size(current_database())) AS database_size,
       pg_database_size(current_database()) AS database_bytes;
