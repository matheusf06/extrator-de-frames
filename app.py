"""
Extrator de frames por link — roda no seu computador.

Cole o link de um vídeo (ou de uma página que tenha um vídeo) e ele baixa o
vídeo com o yt-dlp, separa TODOS os quadros com o ffmpeg e devolve um ZIP.

Instalação (uma vez só):
  1. Instale o Python 3.9+  -> https://www.python.org/downloads/
  2. Instale o ffmpeg       -> https://ffmpeg.org/download.html
     (Windows: `winget install ffmpeg` | Mac: `brew install ffmpeg` | Linux: `sudo apt install ffmpeg`)
  3. No terminal:  pip install flask yt-dlp

Uso:
  python extrator_frames.py
  Depois abra http://localhost:5000 no navegador.

Use só com vídeos que você tem direito de baixar.
"""

import os
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path

from flask import Flask, after_this_request, request, send_file

try:
    import yt_dlp
except ImportError:
    raise SystemExit("Falta o yt-dlp. Rode: pip install yt-dlp")

if not shutil.which("ffmpeg"):
    raise SystemExit("Falta o ffmpeg. Instale e tente de novo (veja as instruções no topo do arquivo).")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 310 * 1024 * 1024

PAGE = """<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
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
.go{margin-top:20px;min-height:48px;width:100%;font-size:17px;font-weight:700;border:0;border-radius:10px;background:#ffc21a;color:#111;cursor:pointer}
button{font:inherit;font-weight:700;border:0;border-radius:9px;cursor:pointer}
button:disabled{opacity:.5}#st{margin-top:16px;font-weight:600}
.bar{height:8px;background:#2a2a2a;border-radius:5px;overflow:hidden;margin-top:14px;display:none}.bar i{display:block;height:100%;width:0;background:#ffc21a}
.hide{display:none}small{color:#8d887f}
</style></head><body><main>
<h1>Vídeo em <span>frames</span></h1>
<p>Envie um vídeo do seu aparelho ou cole um link, e receba todos os quadros num ZIP.</p>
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
<button class="go" id="b">Gerar frames e baixar ZIP</button>
</form><div class="bar" id="bar"><i id="bi"></i></div><p id="st"></p>
<script>
{
const $=i=>document.getElementById(i),f=$('f'),st=$('st'),b=$('b');let modo='arq';
function set(m){modo=m;$('tArq').classList.toggle('on',m==='arq');$('tLink').classList.toggle('on',m==='link');
$('pArq').classList.toggle('hide',m!=='arq');$('pLink').classList.toggle('hide',m!=='link');$('lq').classList.toggle('hide',m!=='link')}
$('tArq').onclick=()=>set('arq');$('tLink').onclick=()=>set('link');
f.onsubmit=e=>{e.preventDefault();
 const fd=new FormData(f);
 if(modo==='arq'){if(!$('arq').files.length){st.textContent='Escolha um vídeo primeiro.';return}
  if($('arq').files[0].size>300*1024*1024){st.textContent='O arquivo passa de 300 MB. Corte o vídeo ou use um trecho menor.';return}
  fd.delete('url')}
 else{if(!/^https?:/i.test($('url').value.trim())){st.textContent='Cole um link que comece com https://';return}fd.delete('arquivo')}
 b.disabled=true;$('bar').style.display='block';$('bi').style.width='0';
 const x=new XMLHttpRequest();x.open('POST','/extrair');x.responseType='blob';
 x.upload.onprogress=ev=>{if(ev.lengthComputable&&modo==='arq'){const p=ev.loaded/ev.total*100;$('bi').style.width=p+'%';st.textContent='Enviando vídeo… '+Math.round(p)+'%'}};
 x.upload.onload=()=>{st.textContent=modo==='arq'?'Separando os frames… pode levar alguns minutos.':'Baixando o vídeo e separando os frames… pode levar alguns minutos.'};
 if(modo==='link')st.textContent='Baixando o vídeo e separando os frames… pode levar alguns minutos.';
 x.onload=async()=>{b.disabled=false;$('bi').style.width='100%';
  if(x.status!==200){st.textContent='Erro: '+await x.response.text();return}
  const a=document.createElement('a');a.href=URL.createObjectURL(x.response);a.download=(x.getResponseHeader('X-Nome')||'frames')+'.zip';document.body.append(a);a.click();a.remove();
  st.textContent='Pronto! '+(x.getResponseHeader('X-Total')||'')+' frames no ZIP.'};
 x.onerror=()=>{b.disabled=false;st.textContent='A conexão caiu. Se o servidor estava parado, espere 1 minuto e tente de novo.'};
 x.send(fd)};
}
</script></main></body></html>"""


def num(v):
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


@app.get("/")
def home():
    return PAGE


@app.post("/extrair")
def extrair():
    arquivo = request.files.get("arquivo")
    url = (request.form.get("url") or "").strip()
    if not (arquivo and arquivo.filename) and not url.startswith(("http://", "https://")):
        return "Envie um vídeo ou cole um link válido.", 400

    fps, ini, fim, larg = (num(request.form.get(k)) for k in ("fps", "ini", "fim", "larg"))
    fmt = "png" if request.form.get("fmt") == "png" else "jpg"
    q = request.form.get("q", "best")

    work = Path(tempfile.mkdtemp(prefix="frames_"))

    @after_this_request
    def limpar(resp):
        shutil.rmtree(work, ignore_errors=True)
        return resp

    if arquivo and arquivo.filename:
        # 1a) Vídeo enviado do aparelho
        ext = Path(arquivo.filename).suffix.lower()[:6] or ".mp4"
        arquivo.save(work / f"video{ext}")
        titulo = Path(arquivo.filename).stem
    else:
        # 1b) Baixar o vídeo do link (yt-dlp acha o vídeo dentro de páginas também)
        altura = "" if q == "best" else f"[height<={q}]"
        opts = {
            "outtmpl": str(work / "video.%(ext)s"),
            "format": f"bestvideo{altura}/best{altura}/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as e:
            texto = str(e)
            if "not a bot" in texto or "Sign in" in texto:
                return ("Esse site (provavelmente o YouTube) bloqueou o download pelo servidor. "
                        "Baixe o vídeo no seu aparelho e use a aba \"Enviar arquivo\"."), 400
            if "Unsupported URL" in texto:
                return "Não encontrei nenhum vídeo nesse link.", 400
            return "Não consegui baixar um vídeo desse link. Tente outro link ou envie o arquivo.", 400
        titulo = (info or {}).get("title") or "video"

    videos = [p for p in work.iterdir() if p.name.startswith("video.")]
    if not videos:
        return "Nenhum vídeo foi baixado desse link.", 400
    video = videos[0]

    nome = "".join(c if c.isalnum() or c in " -_" else "_" for c in titulo).strip()[:60] or "video"

    # 2) Separar os frames com ffmpeg
    out = work / "frames"
    out.mkdir()
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if ini:
        cmd += ["-ss", str(ini)]
    cmd += ["-i", str(video)]
    if fim and fim > (ini or 0):
        cmd += ["-t", str(fim - (ini or 0))]
    filtros = []
    if fps:
        filtros.append(f"fps={fps}")
    if larg:
        filtros.append(f"scale='min({int(larg)},iw)':-2")
    if filtros:
        cmd += ["-vf", ",".join(filtros)]
    else:
        cmd += ["-fps_mode", "passthrough"]  # todos os quadros, sem duplicar nem pular
    if fmt == "jpg":
        cmd += ["-q:v", "2"]
    cmd += [str(out / f"{nome}_%06d.{fmt}")]

    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return f"O ffmpeg falhou: {r.stderr[-500:]}", 500

    imgs = sorted(out.iterdir())
    if not imgs:
        return "Nenhum frame foi gerado (confira início/fim).", 400

    # 3) Empacotar em ZIP
    zip_path = work / f"{uuid.uuid4().hex}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
        for p in imgs:
            z.write(p, p.name)

    resp = send_file(zip_path, mimetype="application/zip", as_attachment=True,
                     download_name=f"{nome}_frames.zip")
    resp.headers["X-Nome"] = f"{nome}_frames".encode("ascii", "ignore").decode() or "frames"
    resp.headers["X-Total"] = str(len(imgs))
    resp.headers["Access-Control-Expose-Headers"] = "X-Nome, X-Total"
    return resp


if __name__ == "__main__":
    print("Abra http://localhost:5000 no navegador")
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    app.run(host=host, port=int(os.environ.get("PORT", 5000)))
