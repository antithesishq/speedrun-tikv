import pymysql,threading,sys
def conn(): return pymysql.connect(host='127.0.0.1',port=4000,user='root',autocommit=True)
r=conn(); c=r.cursor()
c.execute("SELECT VERSION()"); print(c.fetchone()[0])
for s in ["CREATE DATABASE IF NOT EXISTS d","CREATE TABLE IF NOT EXISTS d.t(a INT PRIMARY KEY)"]: c.execute(s)
lost=0; trials=int(sys.argv[1])
for i in range(trials):
  u=f"r{i}"
  c.execute(f"DROP USER IF EXISTS {u}"); c.execute(f"CREATE USER {u}")
  c.execute(f"GRANT SELECT, UPDATE ON d.t TO {u}")
  res={}
  def rv(p):
    st = f'REVOKE UPDATE ON d.t FROM {u}' if p=='UPDATE' else f'GRANT DROP ON d.t TO {u}'
    try: conn().cursor().execute(st); res[p]='ok'
    except Exception as e: res[p]=f'err {e.args[0]}'
  ts=[threading.Thread(target=rv,args=(p,)) for p in ('UPDATE','DROP')]
  [t.start() for t in ts]; [t.join() for t in ts]
  c.execute(f"SHOW GRANTS FOR {u}"); g=" | ".join(x[0] for x in c.fetchall())
  if res.get('UPDATE')=='ok' and res.get('DROP')=='ok' and ('UPDATE' in g.split('`d`')[-1] if '`d`' in g else False):
    lost+=1
    if lost<=3: print(f"trial {i}: REVOKE UPDATE and GRANT DROP both ok but grants = {g}")
print(f"lost revokes: {lost}/{trials}")
