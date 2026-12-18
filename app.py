"""
Extrator de frames — envia um vídeo (ou cola um link) e recebe todos os quadros num ZIP.

O processamento roda em segundo plano no servidor: a página só acompanha o
progresso. Se a aba ficar em segundo plano, a conexão cair ou a página for
recarregada, o trabalho continua e a página retoma de onde parou.

Rodar localmente:
  pip install flask yt-dlp   (e ter o ffmpeg instalado)
  python app.py  ->  http://localhost:5000
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path

from flask import Flask, jsonify, request, send_file

try:
    import yt_dlp
except ImportError:
    raise SystemExit("Falta o yt-dlp. Rode: pip install yt-dlp")

if not shutil.which("ffmpeg"):
    raise SystemExit("Falta o ffmpeg. Instale e tente de novo.")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 310 * 1024 * 1024

BASE = Path(tempfile.gettempdir()) / "extrator_jobs"
BASE.mkdir(exist_ok=True)
JOBS = {}
LOCK = threading.Lock()
MANTER_POR = 2 * 3600  # o ZIP fica disponível por 2 horas


def num(v):
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def upd(jid, **kw):
    with LOCK:
        if jid in JOBS:
            JOBS[jid].update(kw)
            JOBS[jid]["atualizado"] = time.time()


def limpar_antigos():
    while True:
        time.sleep(600)
        agora = time.time()
        with LOCK:
            velhos = [k for k, j in JOBS.items() if agora - j["criado"] > MANTER_POR]
            for k in velhos:
                JOBS.pop(k, None)
        for k in velhos:
            shutil.rmtree(BASE / k, ignore_errors=True)


threading.Thread(target=limpar_antigos, daemon=True).start()


def sondar(video):
    """Duração (s) e fps do vídeo, via ffprobe."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate,r_frame_rate,nb_frames:format=duration",
             "-of", "json", str(video)],
            capture_output=True, text=True, timeout=60)
        d = json.loads(r.stdout or "{}")
        st = (d.get("streams") or [{}])[0]
        dur = float((d.get("format") or {}).get("duration") or 0)

        def fr(s):
            try:
                a, b = s.split("/")
                return float(a) / float(b) if float(b) else 0
            except Exception:
                return 0
        fps = fr(st.get("avg_frame_rate", "0/0")) or fr(st.get("r_frame_rate", "0/0")) or 30
        nb = int(st.get("nb_frames") or 0)
        return dur, fps, nb
    except Exception:
        return 0, 30, 0


def processar(jid, video, url, opts):
    pasta = BASE / jid
    try:
        titulo = opts["titulo"]

        # 1) Baixar do link, se for o caso
        if url:
            upd(jid, fase="baixando", msg="Baixando o vídeo do link…", pct=0)
            q = opts["q"]
            altura = "" if q == "best" else f"[height<={q}]"

            def gancho(d):
                if d.get("status") == "downloading":
                    tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    if tot:
                        upd(jid, pct=round(d.get("downloaded_bytes", 0) / tot * 100, 1),
                            msg=f"Baixando o vídeo do link… {d.get('downloaded_bytes',0)/1048576:.1f} de {tot/1048576:.1f} MB")

            ydl_opts = {
                "outtmpl": str(pasta / "video.%(ext)s"),
                "format": f"bestvideo{altura}/best{altura}/best",
                "noplaylist": True, "quiet": True, "no_warnings": True,
                "progress_hooks": [gancho],
            }
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
            except Exception as e:
                t = str(e)
                if "not a bot" in t or "Sign in" in t:
                    raise RuntimeError("Esse site (provavelmente o YouTube) bloqueou o download pelo servidor. "
                                       "Baixe o vídeo no seu aparelho e use a aba \"Enviar arquivo\".")
                if "Unsupported URL" in t:
                    raise RuntimeError("Não encontrei nenhum vídeo nesse link.")
                raise RuntimeError("Não consegui baixar um vídeo desse link. Tente outro link ou envie o arquivo.")
            vids = [p for p in pasta.iterdir() if p.name.startswith("video.")]
            if not vids:
                raise RuntimeError("Nenhum vídeo foi baixado desse link.")
            video = vids[0]
            titulo = (info or {}).get("title") or titulo

        nome = "".join(c if c.isalnum() or c in " -_" else "_" for c in titulo).strip()[:60] or "video"
        upd(jid, nome=nome)

        # 2) Calcular quantos frames vão sair
        dur, fps_orig, nb = sondar(video)
        ini, fim, fps = opts["ini"] or 0, opts["fim"], opts["fps"]
        trecho = max(0.0, (min(fim, dur) if (fim and dur) else (fim or dur)) - ini)
        if fps:
            total = int(trecho * fps) or 1
        elif nb and not ini and not fim:
            total = nb
        else:
            total = int(trecho * fps_orig) or 1
        upd(jid, fase="separando", total=total, feitos=0, pct=0,
            msg="Separando os frames…", inicio_fase=time.time())

        # 3) ffmpeg com progresso
        out = pasta / "frames"
        out.mkdir(exist_ok=True)
        fmt = opts["fmt"]
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1"]
        if ini:
            cmd += ["-ss", str(ini)]
        cmd += ["-i", str(video)]
        if fim and fim > ini:
            cmd += ["-t", str(fim - ini)]
        filtros = []
        if fps:
            filtros.append(f"fps={fps}")
        if opts["larg"]:
            filtros.append(f"scale='min({int(opts['larg'])},iw)':-2")
        if filtros:
            cmd += ["-vf", ",".join(filtros)]
        else:
            cmd += ["-fps_mode", "passthrough"]
        if fmt == "jpg":
            cmd += ["-q:v", "2"]
        cmd += [str(out / f"{nome}_%06d.{fmt}")]

        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for linha in p.stdout:
            m = re.match(r"frame=(\d+)", linha.strip())
            if m:
                n = int(m.group(1))
                upd(jid, feitos=n, pct=round(min(n / total, 1) * 100, 1))
        p.wait()
        if p.returncode != 0:
            raise RuntimeError("O ffmpeg não conseguiu ler esse vídeo: " + (p.stderr.read() or "")[-300:])
        try:
            video.unlink()  # libera espaço
        except Exception:
            pass

        imgs = sorted(out.iterdir())
        if not imgs:
            raise RuntimeError("Nenhum frame foi gerado (confira início/fim).")

        # 4) ZIP com progresso
        n = len(imgs)
        upd(jid, fase="compactando", total=n, feitos=0, pct=0,
            msg="Montando o ZIP…", inicio_fase=time.time())
        zip_path = pasta / "frames.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
            for i, img in enumerate(imgs, 1):
                z.write(img, img.name)
                img.unlink()
                if i % 25 == 0 or i == n:
                    upd(jid, feitos=i, pct=round(i / n * 100, 1))
        shutil.rmtree(out, ignore_errors=True)
        upd(jid, fase="pronto", pct=100, total=n, feitos=n,
            tamanho=zip_path.stat().st_size, msg=f"Pronto! {n} frames no ZIP.")
    except Exception as e:
        upd(jid, fase="erro", msg=str(e))
        for sub in ("frames",):
            shutil.rmtree(pasta / sub, ignore_errors=True)


@app.post("/extrair")
def extrair():
    arquivo = request.files.get("arquivo")
    url = (request.form.get("url") or "").strip()
    tem_arq = bool(arquivo and arquivo.filename)
    if not tem_arq and not url.startswith(("http://", "https://")):
        return "Envie um vídeo ou cole um link válido.", 400

    with LOCK:
        ativos = sum(1 for j in JOBS.values() if j["fase"] in ("baixando", "separando", "compactando", "na fila"))
    if ativos >= 2:
        return "O servidor já está processando outros vídeos. Tente de novo em alguns minutos.", 429

    jid = uuid.uuid4().hex[:12]
    pasta = BASE / jid
    pasta.mkdir()
    opts = {
        "fps": num(request.form.get("fps")), "ini": num(request.form.get("ini")),
        "fim": num(request.form.get("fim")), "larg": num(request.form.get("larg")),
        "fmt": "png" if request.form.get("fmt") == "png" else "jpg",
        "q": request.form.get("q", "best"), "titulo": "video",
    }
    video = None
    if tem_arq:
        ext = Path(arquivo.filename).suffix.lower()[:6] or ".mp4"
        video = pasta / f"video{ext}"
        arquivo.save(video)
        opts["titulo"] = Path(arquivo.filename).stem
        url = ""

    with LOCK:
        JOBS[jid] = {"fase": "na fila", "msg": "Começando…", "pct": 0, "total": 0, "feitos": 0,
                     "criado": time.time(), "atualizado": time.time(), "nome": "frames"}
    threading.Thread(target=processar, args=(jid, video, url, opts), daemon=True).start()
    return jsonify(id=jid)


@app.get("/status/<jid>")
def status(jid):
    with LOCK:
        j = dict(JOBS.get(jid) or {})
    if not j:
        return jsonify(fase="sumiu", msg="Esse trabalho não existe mais no servidor (ele foi reiniciado ou o prazo de 2 horas passou)."), 404
    resto = None
    if j.get("fase") in ("separando", "compactando") and j.get("feitos"):
        dec = time.time() - j.get("inicio_fase", time.time())
        resto = round(dec / j["feitos"] * max(j["total"] - j["feitos"], 0))
    return jsonify(fase=j["fase"], msg=j["msg"], pct=j["pct"], total=j["total"],
                   feitos=j["feitos"], resto=resto, tamanho=j.get("tamanho"), nome=j.get("nome"))


@app.get("/baixar/<jid>")
def baixar(jid):
    with LOCK:
        j = JOBS.get(jid)
    z = BASE / jid / "frames.zip"
    if not j or j["fase"] != "pronto" or not z.exists():
        return "Esse ZIP não está disponível.", 404
    return send_file(z, mimetype="application/zip", as_attachment=True,
                     download_name=f"{j.get('nome') or 'frames'}_frames.zip")


@app.get("/")
def home():
    return PAGE


PAGE = r"""<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Extrator de frames</title>
<style>
body{margin:0;background:#111;color:#f2efe8;font:16px/1.5 system-ui,sans-serif}
main{max-width:720px;margin:0 auto;padding:40px 18px}
h1{font-size:40px;line-height:1.05;margin:0 0 8px}h1 span{color:#ffc21a}
p{color:#bdb8ae}label{display:block;margin-top:16px;font-weight:600;font-size:14px;color:#bdb8ae}
input,select{width:100%;min-height:46px;font-size:16px;border-radius:10px;border:1px solid #333;background:#1c1c1c;color:#fff;padding:0 12px;box-sizing:border-box}
input[type=file]{padding:10px 12px}
.row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
@media(max-width:520px){.row{grid-template-columns:1fr 1fr}}
.tabs{display:grid;grid-template-columns:1fr 1fr;gap:6px;background:#1c1c1c;border-radius:12px;padding:5px;margin-top:22px}
.tabs button{margin:0;min-height:44px;background:transparent;color:#bdb8ae}
.tabs button.on{background:#ffc21a;color:#111}
button,.btn{font:inherit;font-weight:700;border:0;border-radius:10px;cursor:pointer}
.go,.btn{display:block;text-align:center;text-decoration:none;margin-top:20px;min-height:48px;line-height:48px;width:100%;font-size:17px;background:#ffc21a;color:#111}
button:disabled{opacity:.5}
.hide{display:none}small{color:#8d887f}
#job{margin-top:26px;background:#1a1a1a;border:1px solid #2c2c2c;border-radius:14px;padding:18px}
#job h2{margin:0;font-size:20px}
.etapas{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;margin-top:14px;font-size:13px;color:#77736b}
.etapas div{border-top:4px solid #333;padding-top:6px}
.etapas .on{border-color:#ffc21a;color:#f2efe8}.etapas .ok{border-color:#6c6;color:#bdb8ae}
.bar{height:14px;background:#2a2a2a;border-radius:8px;overflow:hidden;margin-top:16px}.bar i{display:block;height:100%;width:0;background:#ffc21a;transition:width .4s}
.num{display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;margin-top:8px;font-variant-numeric:tabular-nums}
.num b{font-size:22px}
#aviso{margin-top:12px;font-size:14px;color:#bdb8ae}
.err{color:#ff9b8a}
.lnk{background:none;color:#bdb8ae;text-decoration:underline;margin-top:10px;padding:8px 0}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body><main>
<h1>Vídeo em <span>frames</span></h1>
<p>Envie um vídeo do seu aparelho ou cole um link, e receba todos os quadros num ZIP.</p>
<div id="form">
<div class="tabs"><button type="button" id="tArq" class="on">Enviar arquivo</button><button type="button" id="tLink">Colar link</button></div>
<form id="f">
<div id="pArq"><label>Vídeo do seu aparelho<input id="arq" name="arquivo" type="file" accept="video/*"></label><small>Até 300 MB. Funciona com vídeos baixados do YouTube, da galeria, etc.</small></div>
<div id="pLink" class="hide"><label>Link<input id="url" name="url" type="url" placeholder="https://..."></label><small>Vimeo, X, Instagram, sites de notícia, link direto .mp4 e outros. O YouTube costuma bloquear servidores: para vídeos de lá, baixe o vídeo e use "Enviar arquivo".</small></div>
<div class="row">
<label>FPS (vazio = todos)<input name="fps" type="number" step="any" min="0.1"></label>
<label>Início (s)<input name="ini" type="number" step="any" min="0"></label>
<label>Fim (s)<input name="fim" type="number" step="any" min="0"></label>
<label>Formato<select name="fmt"><option value="jpg">JPG</option><option value="png">PNG</option></select></label>
<label>Largura máx. (px)<input name="larg" type="number" min="32"></label>
<label id="lq" class="hide">Qualidade do vídeo<select name="q"><option value="best">Melhor</option><option value="720">Até 720p</option><option value="480">Até 480p</option></select></label>
</div>
<button class="go" id="b">Gerar frames</button>
<p id="st" class="err"></p>
</form>
</div>

<section id="job" class="hide">
 <h2 id="jt">Processando</h2>
 <div class="etapas" id="et"><div>1. Envio</div><div>2. Download</div><div>3. Frames</div><div>4. ZIP</div></div>
 <div class="bar"><i id="bi"></i></div>
 <div class="num"><span><b id="pc">0%</b></span><span id="cont"></span><span id="eta"></span></div>
 <p id="jm"></p>
 <p id="aviso"></p>
 <a class="btn hide" id="dl" href="#">Baixar ZIP</a>
 <button class="lnk" id="novo" type="button">Processar outro vídeo</button>
</section>

<script>
{
const $=i=>document.getElementById(i),f=$('f'),st=$('st'),b=$('b');let modo='arq',timer=null,falhas=0;
const fmtN=n=>Number(n||0).toLocaleString('pt-BR');
const fmtT=s=>s==null?'':s<60?s+' s':Math.floor(s/60)+' min '+(s%60)+' s';
const mem={get(){try{return localStorage.getItem('extrator_job')}catch(e){return null}},set(v){try{v?localStorage.setItem('extrator_job',v):localStorage.removeItem('extrator_job')}catch(e){}}};

function set(m){modo=m;$('tArq').classList.toggle('on',m==='arq');$('tLink').classList.toggle('on',m==='link');
$('pArq').classList.toggle('hide',m!=='arq');$('pLink').classList.toggle('hide',m!=='link');$('lq').classList.toggle('hide',m!=='link')}
$('tArq').onclick=()=>set('arq');$('tLink').onclick=()=>set('link');

function etapa(i){[...$('et').children].forEach((d,k)=>{d.className=k<i?'ok':k===i?'on':''})}
function mostrarJob(){ $('form').classList.add('hide');$('job').classList.remove('hide');$('dl').classList.add('hide') }
function barra(p){$('bi').style.width=p+'%';$('pc').textContent=Math.floor(p)+'%'}

f.onsubmit=e=>{e.preventDefault();st.textContent='';
 const fd=new FormData(f);
 if(modo==='arq'){if(!$('arq').files.length){st.textContent='Escolha um vídeo primeiro.';return}
  if($('arq').files[0].size>300*1024*1024){st.textContent='O arquivo passa de 300 MB. Corte o vídeo ou use um trecho menor.';return}
  fd.delete('url')}
 else{if(!/^https?:/i.test($('url').value.trim())){st.textContent='Cole um link que comece com https://';return}fd.delete('arquivo')}
 b.disabled=true;mostrarJob();etapa(modo==='arq'?0:1);barra(0);$('cont').textContent='';$('eta').textContent='';
 $('jt').textContent=modo==='arq'?'Enviando o vídeo':'Começando';
 $('jm').textContent=modo==='arq'?'Enviando o arquivo para o servidor…':'Conectando ao servidor…';
 $('aviso').textContent=modo==='arq'?'Durante o envio, mantenha esta aba aberta e a tela ligada. Depois que o envio terminar, pode sair: o servidor continua sozinho.':'';
 const x=new XMLHttpRequest();x.open('POST','/extrair');const t0=Date.now();
 x.upload.onprogress=ev=>{if(ev.lengthComputable&&modo==='arq'){const p=ev.loaded/ev.total*100;barra(p);
  $('cont').textContent=(ev.loaded/1048576).toFixed(1)+' de '+(ev.total/1048576).toFixed(1)+' MB';
  const v=ev.loaded/((Date.now()-t0)/1000);if(v>0)$('eta').textContent='faltam ~'+fmtT(Math.round((ev.total-ev.loaded)/v))}};
 x.onload=()=>{b.disabled=false;
  if(x.status!==200){voltar(x.responseText||'Erro no servidor.');return}
  const id=JSON.parse(x.responseText).id;mem.set(id);acompanhar(id)};
 x.onerror=()=>{b.disabled=false;voltar('A conexão caiu durante o envio. Confira a internet e tente de novo (se o servidor estava parado, ele leva ~1 minuto para ligar).')};
 x.send(fd)};

function voltar(m){clearTimeout(timer);mem.set(null);$('job').classList.add('hide');$('form').classList.remove('hide');st.textContent=m;document.title='Extrator de frames'}

function acompanhar(id){clearTimeout(timer);mostrarJob();
 $('aviso').textContent='Pode trocar de aba ou bloquear a tela: o servidor continua trabalhando, e ao voltar aqui o progresso aparece de novo. Só não feche esta página por mais de 15 minutos, porque o servidor gratuito desliga quando ninguém o acessa. O ZIP fica disponível por 2 horas.';
 const tick=async()=>{
  try{const r=await fetch('/status/'+id,{cache:'no-store'});const j=await r.json();falhas=0;
   if(j.fase==='sumiu'){voltar(j.msg);return}
   const idx={'na fila':1,baixando:1,separando:2,compactando:3,pronto:4,erro:-1}[j.fase];
   if(idx>=0)etapa(idx);barra(j.pct||0);
   $('jt').textContent={'na fila':'Na fila',baixando:'Baixando o vídeo',separando:'Separando os frames',compactando:'Montando o ZIP',pronto:'Pronto!',erro:'Deu erro'}[j.fase]||'';
   $('jm').textContent=j.msg||'';
   $('cont').textContent=j.total&&j.fase!=='baixando'?fmtN(j.feitos)+' de '+fmtN(j.total)+(j.fase==='compactando'?' no ZIP':' frames'):'';
   $('eta').textContent=j.resto!=null?'faltam ~'+fmtT(j.resto):'';
   document.title=j.fase==='pronto'?'✓ Pronto — Extrator':'('+Math.floor(j.pct||0)+'%) Extrator de frames';
   if(j.fase==='pronto'){const a=$('dl');a.href='/baixar/'+id;a.textContent='Baixar ZIP ('+(j.tamanho/1048576).toFixed(1)+' MB)';a.classList.remove('hide');$('eta').textContent='';$('aviso').textContent='O ZIP fica disponível por 2 horas.';return}
   if(j.fase==='erro'){$('jm').className='err';$('aviso').textContent='';mem.set(null);return}
  }catch(e){falhas++;$('aviso').textContent='Sem conexão com o servidor agora… tentando de novo ('+falhas+'). O trabalho continua lá.'}
  timer=setTimeout(tick,falhas?4000:1500)};
 tick()}

$('novo').onclick=()=>{mem.set(null);clearTimeout(timer);$('jm').className='';$('job').classList.add('hide');$('form').classList.remove('hide');document.title='Extrator de frames'};
document.addEventListener('visibilitychange',()=>{const id=mem.get();if(!document.hidden&&id&&!$('job').classList.contains('hide'))acompanhar(id)});

const salvo=mem.get();if(salvo)acompanhar(salvo);
}
</script></main></body></html>"""


if __name__ == "__main__":
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    print("Abra http://localhost:5000 no navegador")
    app.run(host=host, port=int(os.environ.get("PORT", 5000)), threaded=True)
