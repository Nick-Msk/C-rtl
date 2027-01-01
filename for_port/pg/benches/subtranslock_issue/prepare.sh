for i in $(seq 2 70); do
  echo "SAVEPOINT s$i; UPDATE pgbench_accounts SET abalance = abalance + 1 WHERE aid = :aid;" >> subtrans_test.sql
done
echo "COMMIT;" >> subtrans_test.sql
