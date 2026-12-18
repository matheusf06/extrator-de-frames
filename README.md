# Extrator de frames

Gera todos os frames (quadro por quadro) de um vídeo.

- `app.py` + `Dockerfile`: servidor que recebe um link (de vídeo ou de página com vídeo), baixa com yt-dlp e separa os frames com ffmpeg. Pronto para o Render.
- `site-estatico/`: versão que roda só no navegador, a partir de um arquivo de vídeo.
