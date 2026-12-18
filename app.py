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

PAGE = """<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Extrator de frames por link</title>
<style>
body{margin:0;background:#111;color:#f2efe8;font:16px/1.5 system-ui,sans-serif}
main{max-width:720px;margin:0 auto;padding:40px 18px}
h1{font-size:40px;line-height:1.05;margin:0 0 8px}h1 span{color:#ffc21a}
p{color:#bdb8ae}label{display:block;margin-top:16px;font-weight:600;font-size:14px;color:#bdb8ae}
input,select{width:100%;min-height:46px;font-size:16px;border-radius:10px;border:1px solid #333;background:#1c1c1c;color:#fff;padding:0 12px;box-sizing:border-box}
.row{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px}
button{margin-top:20px;min-height:48px;width:100%;font-size:17px;font-weight:700;border:0;border-radius:10px;background:#ffc21a;color:#111;cursor:pointer}
button:disabled{opacity:.5}#st{margin-top:16px;font-weight:600}
</style></head><body><main>
<h1>Link em <span>frames</span></h1>
<p>Cole o link de um vídeo ou de uma página com vídeo (YouTube, Instagram, Vimeo, X, sites de notícia, link direto .mp4 e centenas de outros).</p>
<form id="f">
<label>Link<input name="url" type="url" required placeholder="https://..."></label>
<div class="row">
<label>FPS (vazio = todos)<input name="fps" type="number" step="any" min="0.1"></label>
<label>Início (s)<input name="ini" type="number" step="any" min="0"></label>
<label>Fim (s)<input name="fim" type="number" step="any" min="0"></label>
</div>
<div class="row">
<label>Formato<select name="fmt"><option value="jpg">JPG</option><option value="png">PNG</option></select></label>
<label>Largura máx. (px)<input name="larg" type="number" min="32"></label>
<label>Qualidade do vídeo<select name="q"><option value="best">Melhor</option><option value="720">Até 720p</option><option value="480">Até 480p</option></select></label>
</div>
<button id="b">Gerar frames e baixar ZIP</button>
</form><p id="st"></p>
<script>
const f=document.getElementById('f'),st=document.getElementById('st'),b=document.getElementById('b');
f.onsubmit=async e=>{e.preventDefault();b.disabled=true;st.textContent='Baixando o vídeo e separando os frames… pode levar alguns minutos.';
try{const r=await fetch('/extrair',{method:'POST',body:new FormData(f)});
if(!r.ok){st.textContent='Erro: '+await r.text();return}
const blob=await r.blob(),a=document.createElement('a');a.href=URL.createObjectURL(blob);
a.download=(r.headers.get('X-Nome')||'frames')+'.zip';a.click();st.textContent='Pronto! '+(r.headers.get('X-Total')||'')+' frames no ZIP.';}
catch(err){st.textContent='Erro: '+err}finally{b.disabled=false}};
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
    url = (request.form.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return "Link inválido.", 400

    fps, ini, fim, larg = (num(request.form.get(k)) for k in ("fps", "ini", "fim", "larg"))
    fmt = "png" if request.form.get("fmt") == "png" else "jpg"
    q = request.form.get("q", "best")

    work = Path(tempfile.mkdtemp(prefix="frames_"))

    @after_this_request
    def limpar(resp):
        shutil.rmtree(work, ignore_errors=True)
        return resp

    # 1) Baixar o vídeo (yt-dlp acha o vídeo dentro de páginas também)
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
        return f"Não consegui encontrar/baixar um vídeo nesse link. ({e})", 400

    videos = [p for p in work.iterdir() if p.name.startswith("video.")]
    if not videos:
        return "Nenhum vídeo foi baixado desse link.", 400
    video = videos[0]

    titulo = (info or {}).get("title") or "video"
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
