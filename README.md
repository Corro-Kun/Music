# Music DL

Buscador y descargador de música de YouTube en MP3, con un click.

## Uso con Docker (recomendado)

1. Copia `.env.example` a `.env` y pon tu carpeta de música en `MUSIC_PATH`
   (por defecto `/home/Corro-Kun/Music`, la misma que usa Navidrome) y el puerto
   en `APP_PORT`. `.env` no se sube a Git.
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

### Solución permanente: IP residencial con Cloudflare Tunnel

Las cookies y los PO tokens ayudan, pero **no cambian la IP**. YouTube puede
volver a marcar la IP de AWS en cualquier momento, como ya pasó. La única
solución estable es que la descarga salga desde tu conexión de casa.

Si la app corre en tu equipo local (el mismo que tiene tu carpeta de música y
Navidrome), expónla con Cloudflare Tunnel:

1. Deja la app local corriendo en `http://localhost:8081`.
2. En Cloudflare Zero Trust → Networks → Tunnels, abre tu túnel y añade un
   **Public Hostname**:
   - Subdomain: `music` (o el que prefieras)
   - Domain: tu dominio
   - Service: `HTTP`
   - URL: `IP_DE_TU_EQUIPO:8081` (por ejemplo `192.168.1.50:8081`)
3. Guarda y prueba:

```bash
curl -s https://music.tudominio.com/api/health
```

4. Usa esa URL en lugar de la de AWS. Los MP3 se escriben directamente en tu
   biblioteca local y Navidrome los ve al instante.

Para una prueba rápida sin configurar DNS:

```bash
docker run -d --name musicdl-tunnel --network host \
  cloudflare/cloudflared:latest tunnel --no-autoupdate \
  --url http://127.0.0.1:8081
docker logs musicdl-tunnel 2>&1 | grep trycloudflare
```

Ese túnel rápido es temporal. Para uso permanente usa el túnel con nombre.

Ventajas: sin proxy, sin coste por GB, IP residencial y la biblioteca correcta.
Requiere que el equipo esté encendido. Si expones la app a Internet, considera
protegerla con Cloudflare Access.

### Si tienes que quedarte en AWS

Cookies y PO tokens son necesarios, pero no permanentes. Si la IP vuelve a
quedar marcada, configura un proxy residencial.

#### Solución 1: cookies (necesaria)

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

#### Solución 2: proveedor de PO tokens (incluido)

YouTube también exige un **PO token** en las IP de datacenter. El
`docker-compose.yml` ya levanta `bgutil-provider`, que genera esos tokens, y la
app lo usa automáticamente en `http://bgutil-provider:4416`.

Verifica que está activo:

```bash
curl -s https://tudominio.com/api/health
```

Debe mostrar `"pot_provider": true` y `"pot_reachable": true`. El health también
incluye `"yt_dlp_version"` para comprobar que la imagen está actualizada.

El compose usa por defecto `default,-web_embedded`, que mantiene la lista
oficial de yt-dlp y quita el cliente que ahora devuelve SABR/vacío. No fijes
`mweb,tv,web_safari`: `mweb` y `web_safari` pueden no devolver audio.

Si quieres probar otro orden:

```env
YTDLP_PLAYER_CLIENTS=default,-web_embedded
```

Recrea con `docker compose up -d --force-recreate`. El health mostrará el valor
en `"player_clients"`.

#### Solución 3: proxy residencial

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

## Desplegar por Git

`.env` y `cookies/cookies.txt` están en `.gitignore`: **no se suben**. En el
servidor, crea una sola vez el `.env` a partir del ejemplo y copia las cookies
aparte:

```bash
cp .env.example .env
nano .env   # ajusta MUSIC_PATH, APP_PORT, PUID/PGID
mkdir -p cookies
# sube cookies.txt con scp al servidor:
# scp cookies.txt usuario@servidor:/ruta/music-stack/cookies/cookies.txt
chmod 600 cookies/cookies.txt
```

Cada despliegue:

```bash
git pull
docker compose up -d --build --force-recreate
```

Comprueba que las cookies no están versionadas antes de hacer commit:

```bash
git status --short
git check-ignore -v .env cookies/cookies.txt
```

## Notas

- YouTube cambia seguido: si algo deja de funcionar, reconstruye la imagen con `docker compose build --pull --no-cache` para actualizar `yt-dlp`.
- Para videos con restricción de edad puedes montar un `cookies.txt` y definir `COOKIES_FILE=/cookies/cookies.txt`.
- No descargues contenido con derechos de autor sin permiso.
