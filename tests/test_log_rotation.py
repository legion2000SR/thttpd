import os,tempfile,subprocess,socket,time,signal,pathlib
root=str(pathlib.Path(__file__).resolve().parent.parent)
with tempfile.TemporaryDirectory() as d:
 p=pathlib.Path(d); (p/'index.html').write_text('LOG_ROT_OK'); log=p/'access.log'; log.write_bytes(b'X'*(1024*1024+100)); os.chmod(d,0o755);os.chmod(log,0o600)
 import pwd
 nobody=pwd.getpwnam('nobody')
 if os.geteuid() == 0:
  os.chown(log,nobody.pw_uid,nobody.pw_gid)
  os.chown(d,nobody.pw_uid,nobody.pw_gid)
 server_user = 'nobody' if os.geteuid() == 0 else pwd.getpwuid(os.geteuid()).pw_name
 probe=socket.socket();probe.bind(("127.0.0.1",0));port=probe.getsockname()[1];probe.close()
 cfg=p/'server.conf';cfg.write_text(f'port={port}\nprotocol=ipv4\ndir={d}\nuser={server_user}\nchroot=0\nlogfile={log}\nlog_rotate_size=1\nlog_rotate_keep=3\nworkers=2\n')
 def drop():
  if os.geteuid() == 0:
   os.setgroups([]);os.setgid(nobody.pw_gid);os.setuid(nobody.pw_uid)
 proc=subprocess.Popen([root+'/thttpd','-C',str(cfg),'-D'],cwd=d,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,preexec_fn=drop)
 try:
  for j in range(30):
   if proc.poll() is not None:raise Exception('server exited: '+str(proc.stderr.read()))
   try:
    s=socket.create_connection(('127.0.0.1',port),timeout=1);s.sendall(b'GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n');data=s.recv(2048);s.close();break
   except OSError:time.sleep(.15)
  print('HTTP:',data.split(b'\r\n')[0]);time.sleep(3)
  print('rotated:',(p/'access.log.1').exists(),'newlog:',log.exists(),'lock:',(p/'access.log.rotate.lock').exists())
  assert (p/'access.log.1').exists() and log.exists()
 finally:proc.terminate();proc.wait(timeout=5)
