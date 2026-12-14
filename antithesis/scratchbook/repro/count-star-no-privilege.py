import pymysql
r=pymysql.connect(host='127.0.0.1',port=4000,user='root')
c=r.cursor()
for s in ["DROP DATABASE IF EXISTS d","CREATE DATABASE d","CREATE TABLE d.t(a INT PRIMARY KEY, secret VARCHAR(20))","INSERT INTO d.t VALUES (1,'x'),(2,'y'),(3,'z')","DROP USER IF EXISTS u","CREATE USER u","GRANT USAGE ON *.* TO u","DROP USER IF EXISTS v","CREATE USER v","GRANT SELECT ON d.t TO v","REVOKE SELECT ON d.t FROM v"]:
    c.execute(s)
c.execute("SELECT VERSION()"); print(c.fetchone()[0])
for user in ('u','v'):
  u=pymysql.connect(host='127.0.0.1',port=4000,user=user)
  uc=u.cursor()
  uc.execute("SHOW GRANTS"); print(user, [g[0] for g in uc.fetchall()])
  for q in ["SELECT COUNT(*) FROM d.t","SELECT count(*) FROM d.t","SELECT Count(*) FROM d.t","SELECT 1 FROM d.t","SELECT COUNT(1) FROM d.t","SELECT COUNT(*) FROM d.t WHERE secret='y'","SELECT 1 FROM d.t WHERE secret LIKE 'y%'","SELECT a FROM d.t","SELECT EXISTS(SELECT 1 FROM d.t)"]:
    try: uc.execute(q); print(f"  ALLOWED {q!r} -> {uc.fetchall()}")
    except Exception as e: print(f"  denied  {q!r} -> {e.args[0]}")
