psql -d bench19 -c "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ; SELECT count(*) FROM pgbench_branches; SELECT pg_sleep(35); COMMIT;" &


