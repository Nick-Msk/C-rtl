createdb bench19;

pgbench -i -s 150 bench19

psql -d bench19 -c "SELECT pg_size_pretty(pg_database_size('bench19'));"

pgbench -c 16 -j 8 -T 30 -P 5 bench19


