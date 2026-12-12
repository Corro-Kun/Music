# Music DL

Buscador y descargador de música de YouTube en MP3, con un click.

## Uso con Docker (recomendado)

1. Edita `.env` y pon tu carpeta de música en `MUSIC_PATH` (por defecto `/home/Corro-Kun/Music`, la misma que usa Navidrome) y el puerto en `APP_PORT`.
2. Levanta el contenedor:

```bash
docker compose up -d --build
```

3. Abre <http://localhost:8081>, busca una canción o pega un enlace de YouTube y pulsa **Descargar**.

Para usar otra carpeta sin editar el archivo:

```bash
MUSIC_PATH=/ruta/a/tu/musica docker compose up -d --build
```

Los MP3 quedan organizados como `Música/<canal o artista>/<título>.mp3`, con el artista, el álbum (igual al título de la canción) y la carátula incrustados. Al terminar, la web muestra la ruta y un enlace **Abrir MP3**.

## Uso local (sin Docker)

Necesitas Python 3.10+ y `ffmpeg` instalado.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

La app queda en <http://localhost:8000>. Por defecto guarda en `./music`; puedes cambiarlo con `MUSIC_DIR=/ruta/a/tu/musica python app.py`.

## YouTube pide iniciar sesión o dice "not a bot"

Ocurre cuando la app corre en un VPS/servidor (AWS, CloudFront, etc.): YouTube
bloquea las IP de datacenter. En local normalmente no pasa.

### Solución 1: cookies (recomendada)

1. Inicia sesión en YouTube y exporta las cookies de `youtube.com` en formato
   Netscape con una extensión como "Get cookies.txt LOCALLY".
2. Guarda el archivo en `cookies/cookies.txt` (junto a `docker-compose.yml`).
3. Recrea el contenedor:

```bash
docker compose up -d --force-recreate
```

4. Verifica:

```bash
curl -s https://tudominio.com/api/health
```

Debe aparecer `"cookies_loaded": true` y `"cookies_auth": true`. Si sigue
fallando, vuelve a exportar las cookies: suelen caducar.

### Solución 2: proveedor de PO tokens (incluido)

YouTube también exige un **PO token** en las IP de datacenter. El
`docker-compose.yml` ya levanta `bgutil-provider`, que genera esos tokens, y la
app lo usa automáticamente en `http://bgutil-provider:4416`.

Verifica que está activo:

```bash
curl -s https://tudominio.com/api/health
```

Debe mostrar `"pot_provider": true` y `"pot_reachable": true`.

El compose usa por defecto los clientes `mweb,tv,web_safari`, que suelen ser
menos propensos al bloqueo. Si quieres probar otro orden:

```env
YTDLP_PLAYER_CLIENTS=default,tv
```

Recrea con `docker compose up -d --force-recreate`. El health mostrará el valor
en `"player_clients"`.

### Solución 3: proxy residencial

Si las cookies y los PO tokens no bastan (IP muy marcada), define un proxy
residencial/móvil en `.env`:

```env
PROXY_URL=http://usuario:password@host:puerto
```

También sirve `socks5://...`. Luego recrea el contenedor.

## Publicarlo en un dominio

La app debe recibir **todas** las rutas, no solo `/`. Si `/` funciona pero `/api/search` devuelve HTML, el proxy no está enviando `/api/` al contenedor.

Comprueba desde el servidor:

```bash
curl -i "https://tudominio.com/api/search?q=musica"
```

Debe responder `Content-Type: application/json` y una lista `[...]`. Si responde `text/html`, revisa el proxy.

Ejemplo de Nginx en `nginx.conf.example` (raíz y subcarpeta). Lo importante:

```nginx
location / {
    proxy_pass http://127.0.0.1:8081;
    proxy_read_timeout 300s;
}
```

No uses `location = /` (solo coincide con la raíz) ni un `try_files ... /index.html` que capture `/api/` antes de llegar a la app.

## Notas

- YouTube cambia seguido: si algo deja de funcionar, reconstruye la imagen con `docker compose build --pull --no-cache` para actualizar `yt-dlp`.
- Para videos con restricción de edad puedes montar un `cookies.txt` y definir `COOKIES_FILE=/cookies/cookies.txt`.
- No descargues contenido con derechos de autor sin permiso.
