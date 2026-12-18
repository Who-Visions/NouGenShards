#!/usr/bin/env python
"""vidloop - previs -> (video model) -> C++ post. Three-stage loop, provider-agnostic.
  previs  [k=v ...] -o out.mp4        render C++ animatic (edit params, re-run: free)
  sheet   in.mp4 -o sheet.png [-n 8]  contact sheet so the coach (Claude/Codex/Gemini) can LOOK at frames and verify
  post    in.mp4 -o out.mp4 op=recolor|portal [k=v ...]   targeted fix via C++ renderer (no regeneration)
  gen     previs.mp4 --ref still.png --prompt "..." -o out.mp4   send to video provider (env-configured, see below)
Gen provider is env-driven, never hardcoded: VIDLOOP_GEN_URL (submit endpoint), VIDLOOP_GEN_STATUS_URL ({id} placeholder),
VIDLOOP_GEN_KEY_NAME (keymaker slot; resolved via ~/.nougen/bin/keyfor.py --exec at call time). UNVERIFIED against a live provider."""
import sys, os, subprocess, shutil, json, time, argparse, pathlib, re, tempfile
HERE = pathlib.Path(os.environ.get("VIDLOOP_HOME") or pathlib.Path(__file__).resolve().parent)
ROOT = pathlib.Path(os.environ.get("NOUGEN_ROOT") or pathlib.Path.home()/".nougen")
KEYFOR = ROOT/"bin"/"keyfor.py"
EXE = ".exe" if os.name == "nt" else ""
NW = 0x08000000 if os.name == "nt" else 0
def kv(items): return {k: v for k, _, v in (s.partition("=") for s in items if "=" in s)}
def probe(path):
    r = subprocess.run(["ffprobe","-v","error","-select_streams","v:0","-show_entries","stream=width,height,r_frame_rate","-of","json",path],capture_output=True,text=True,creationflags=NW)
    s = json.loads(r.stdout)["streams"][0]; n,d = s["r_frame_rate"].split("/"); return int(s["width"]),int(s["height"]),float(n)/float(d)
def enc(w,h,fps,out): return ["ffmpeg","-y","-v","error","-f","rawvideo","-pix_fmt","rgb24","-s",f"{w}x{h}","-r",str(fps),"-i","-","-c:v","libx264","-pix_fmt","yuv420p",out]
def cmd_previs(a,kvs):
    p = {"w":"640","h":"360","fps":"24",**kvs}
    r = subprocess.Popen([str(HERE/("previs"+EXE)),*[f"{k}={v}" for k,v in p.items()]],stdout=subprocess.PIPE,creationflags=NW)
    e = subprocess.Popen(enc(p["w"],p["h"],p["fps"],a.o),stdin=r.stdout,creationflags=NW); r.stdout.close(); e.wait(); r.wait(); return e.returncode or r.returncode
def cmd_sheet(a,_):
    n = a.n
    w,h,fps = probe(a.inp); r = subprocess.run(["ffprobe","-v","error","-count_packets","-select_streams","v:0","-show_entries","stream=nb_read_packets","-of","csv=p=0",a.inp],capture_output=True,text=True,creationflags=NW)
    tot = int(r.stdout.strip().split(",")[0]); step = max(1,tot//n)
    return subprocess.run(["ffmpeg","-y","-v","error","-i",a.inp,"-vf",f"select='not(mod(n,{step}))',scale=320:-1,tile={min(n,4)}x{(n+3)//4}","-frames:v","1",a.o],creationflags=NW).returncode
def cmd_post(a,kvs):
    w,h,fps = probe(a.inp); kvs = {"w":str(w),"h":str(h),"fps":str(fps),**kvs}
    td = tempfile.mkdtemp(prefix="vidloop_", dir=os.path.dirname(os.path.abspath(a.o)) or None); tmp = os.path.join(td,"v.mp4")
    d = p = e = None
    try:
        d = subprocess.Popen(["ffmpeg","-v","error","-i",a.inp,"-f","rawvideo","-pix_fmt","rgb24","-"],stdout=subprocess.PIPE,creationflags=NW)
        p = subprocess.Popen([str(HERE/("post"+EXE)),*[f"{k}={v}" for k,v in kvs.items()]],stdin=d.stdout,stdout=subprocess.PIPE,creationflags=NW); d.stdout.close()
        e = subprocess.Popen(enc(w,h,fps,tmp),stdin=p.stdout,creationflags=NW); p.stdout.close(); e.wait(); p.wait(); d.wait()
        if e.returncode: return e.returncode
        # carry original audio if any
        return subprocess.run(["ffmpeg","-y","-v","error","-i",tmp,"-i",a.inp,"-map","0:v","-map","1:a?","-c","copy","-shortest",a.o],creationflags=NW).returncode
    finally:
        for pr in (e,p,d):
            if pr is not None and pr.poll() is None: pr.kill()
        shutil.rmtree(td,ignore_errors=True)
def cmd_plate(a,kvs):
    """Degrade a too-clean reference still toward a filmic plate (video's finding: clean refs -> plastic). Params: grain soft sat vig contrast."""
    g=float(kvs.get("grain",18)); sf=float(kvs.get("soft",0.6)); sat=float(kvs.get("sat",0.85)); vg=kvs.get("vig","PI/5")
    if not re.fullmatch(r"(PI/)?[0-9]+(\.[0-9]+)?",vg): print("bad vig: use a number or PI/<number>",file=sys.stderr); return 2
    ct=float(kvs.get("contrast",1.05))
    vf=f"gblur=sigma={sf},eq=saturation={sat}:contrast={ct},noise=alls={g}:allf=t+u,vignette={vg}"
    return subprocess.run(["ffmpeg","-y","-v","error","-i",a.inp,"-vf",vf,"-frames:v","1",a.o],creationflags=NW).returncode
def cmd_cost(a,kvs):
    """Estimate gen spend before rendering. Rates are env/arg-driven (VIDLOOP_CREDITS_PER_SEC, VIDLOOP_USD_PER_CREDIT); no built-in prices."""
    sec=float(kvs.get("secs",30)); n=int(kvs.get("takes",1))
    cps=float(kvs.get("cps",os.environ.get("VIDLOOP_CREDITS_PER_SEC","nan"))); upc=float(kvs.get("usd_per_credit",os.environ.get("VIDLOOP_USD_PER_CREDIT","nan")))
    if cps!=cps: print("UNKNOWN: pass cps=<credits/sec> or set VIDLOOP_CREDITS_PER_SEC (source video claimed ~1/sec for one provider; verify live)"); return 2
    c=sec*cps*n; print(f"{sec:g}s x {n} takes = {c:g} credits"+(f" = ${c*upc:.2f}" if upc==upc else "")); return 0
def cmd_gen(a,_):
    import urllib.request, urllib.parse, base64, ipaddress, socket
    url = os.environ.get("VIDLOOP_GEN_URL"); st = os.environ.get("VIDLOOP_GEN_STATUS_URL"); slot = os.environ.get("VIDLOOP_GEN_KEY_NAME")
    if not (url and st and slot): print("UNCONFIGURED: set VIDLOOP_GEN_URL, VIDLOOP_GEN_STATUS_URL, VIDLOOP_GEN_KEY_NAME",file=sys.stderr); return 2
    kenv = os.environ.get("VIDLOOP_GEN_KEY_ENV","VIDLOOP_GEN_KEY")
    if not os.environ.get(kenv):  # re-exec self under keymaker so the secret only lives in the child env, never printed
        return subprocess.run([sys.executable,str(KEYFOR),slot,"--as",kenv,"--exec","--",sys.executable,*sys.argv],creationflags=NW).returncode
    key = os.environ[kenv]
    def b64(p):
        with open(p,"rb") as f: return base64.b64encode(f.read()).decode()
    body = json.dumps({"prompt":a.prompt,"reference_video_b64":b64(a.inp),"reference_image_b64":b64(a.ref) if a.ref else None}).encode()
    class _NoRedirect(urllib.request.HTTPRedirectHandler):  # never forward the bearer token to another origin
        def redirect_request(self, *x, **k): return None
    opener = urllib.request.build_opener(_NoRedirect)
    def _ok_host(u, hosts=None):
        p = urllib.parse.urlparse(u)
        if p.scheme != "https" or p.port not in (None, 443) or not p.hostname: return False
        if hosts is not None and p.hostname.lower() not in hosts: return False
        try:
            for ai in socket.getaddrinfo(p.hostname, 443, proto=socket.IPPROTO_TCP):
                ip = ipaddress.ip_address(ai[4][0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast: return False
        except (OSError, ValueError): return False
        return True
    if "{id}" in urllib.parse.urlparse(st)._replace(path="",params="",query="",fragment="").geturl(): print("{id} must be in the status path or query",file=sys.stderr); return 2
    for u in (url, st.replace("{id}","x")):
        if not _ok_host(u): print("refusing provider URL (need https, port 443, public host)",file=sys.stderr); return 2
    req = urllib.request.Request(url,body,{"Content-Type":"application/json","Authorization":f"Bearer {key}"}); jid = json.load(opener.open(req))["id"]
    allowed = {h.strip().lower() for h in os.environ.get("VIDLOOP_GEN_DL_HOSTS","").split(",") if h.strip()}
    allowed |= {urllib.parse.urlparse(url).hostname, urllib.parse.urlparse(st).hostname}
    while True:
        s = json.load(opener.open(urllib.request.Request(st.replace("{id}",urllib.parse.quote(str(jid),safe="")),headers={"Authorization":f"Bearer {key}"})))
        if s.get("status") in ("done","succeeded","completed"):
            vu = urllib.parse.urlparse(str(s.get("video_url","")))
            if not _ok_host(vu.geturl(), allowed):
                print("refusing video_url outside allowed https hosts (set VIDLOOP_GEN_DL_HOSTS)",file=sys.stderr); return 2
            with urllib.request.build_opener(_NoRedirect).open(vu.geturl()) as r, open(a.o,"wb") as f: shutil.copyfileobj(r,f)  # no auth header, no redirects
            return 0
        if s.get("status") in ("failed","error"): print(s,file=sys.stderr); return 1
        time.sleep(10)
def receipt(stage,out,rc,kvs):
    """NouGen-native: every stage leaves a local ledger line (Truth Anchor: exit code + output size) and, if VIDLOOP_SHARD=1, a vault shard."""
    ok = rc==0 and os.path.exists(out); line = {"ts":time.strftime("%Y-%m-%dT%H:%M:%S%z"),"stage":stage,"out":out,"rc":rc,"bytes":os.path.getsize(out) if os.path.exists(out) else 0,"params":kvs}
    try:
        with open(ROOT/"logs"/"vidloop.jsonl","a",encoding="utf-8") as f: f.write(json.dumps(line)+"\n")
    except OSError: pass
    if os.environ.get("VIDLOOP_SHARD")=="1" and ok:
        ng = shutil.which("nougen")
        if ng:
            try: subprocess.run([ng,"add",f"vidloop {stage} ok: {out} {json.dumps(kvs)}","--tags","vidloop,video"],capture_output=True,creationflags=NW)
            except OSError as e: print("shard skipped:",e,file=sys.stderr)
        else: print("shard skipped: nougen not on PATH",file=sys.stderr)
    print(("OK " if ok else "FAIL ")+stage+" -> "+out,file=sys.stderr)
ap = argparse.ArgumentParser(); sp = ap.add_subparsers(dest="c",required=True)
for c in ("previs","sheet","post","gen","plate","cost"):
    q = sp.add_parser(c); q.add_argument("-o",required=(c!="cost"))
    if c not in ("previs","cost"): q.add_argument("inp")
    if c=="sheet": q.add_argument("-n",type=int,default=8)
    if c=="gen": q.add_argument("--ref"); q.add_argument("--prompt",required=True)
kvs = kv([x for x in sys.argv[1:] if "=" in x and not x.startswith("-")]); a = ap.parse_args([x for x in sys.argv[1:] if x not in sys.argv[1:] or not ("=" in x and not x.startswith("-"))])
rc = ({"previs":cmd_previs,"sheet":cmd_sheet,"post":cmd_post,"gen":cmd_gen,"plate":cmd_plate,"cost":cmd_cost}[a.c](a,kvs)); (receipt(a.c,a.o,rc,kvs) if a.o else None); sys.exit(rc)
