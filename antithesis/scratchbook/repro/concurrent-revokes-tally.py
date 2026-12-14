import pymysql,threading,sys
def conn(): return pymysql.connect(host='127.0.0.1',port=4000,user='root',autocommit=True)
r=conn(); c=r.cursor()
c.execute("SELECT VERSION()"); print(c.fetchone()[0])
for s in ["CREATE DATABASE IF NOT EXISTS d","CREATE TABLE IF NOT EXISTS d.t(a INT PRIMARY KEY)"]: c.execute(s)
stats={}; lost=0; trials=int(sys.argv[1])
for i in range(trials):
  u=f"r{i}"
  c.execute(f"DROP USER IF EXISTS {u}"); c.execute(f"CREATE USER {u}")
  c.execute(f"GRANT SELECT, UPDATE, DROP ON d.t TO {u}")
  res={}
  def rv(p):
    try: conn().cursor().execute(f"REVOKE {p} ON d.t FROM {u}"); res[p]='ok'
    except Exception as e: res[p]=f'err {e.args[0]}'
  ts=[threading.Thread(target=rv,args=(p,)) for p in ('UPDATE','DROP')]
  [t.start() for t in ts]; [t.join() for t in ts]
  c.execute(f"SHOW GRANTS FOR {u}"); g=" | ".join(x[0] for x in c.fetchall())
  stats[(res.get('UPDATE'),res.get('DROP'))]=stats.get((res.get('UPDATE'),res.get('DROP')),0)+1
  if res.get('UPDATE')=='ok' and res.get('DROP')=='ok' and ('UPDATE' in g.split('ON')[1] if False else (' UPDATE' in g or ',UPDATE' in g or 'DROP' in g.replace('DROP USER',''))):
    lost+=1
    if lost<=3: print(f"trial {i}: both REVOKEs ok but grants = {g}")
print(stats); print(f"lost revokes: {lost}/{trials}")
