# Cookies de YouTube

Coloca aquí un archivo llamado exactamente `cookies.txt` para que yt-dlp pueda
autenticarse cuando YouTube bloquea la IP del servidor con el mensaje
"Sign in to confirm you're not a bot".

## Cómo obtenerlo

1. Abre YouTube en tu navegador e inicia sesión con una cuenta (mejor una cuenta
   secundaria, no tu cuenta principal).
2. Instala una extensión para exportar cookies en formato Netscape, por ejemplo
   "Get cookies.txt LOCALLY" (Chrome/Firefox).
3. Exporta las cookies de `youtube.com`.
4. Guarda el archivo como:

```
cookies/cookies.txt
```

5. Reinicia la app:

```bash
docker compose up -d --force-recreate
```

6. Comprueba que se cargaron:

```bash
curl -s https://tudominio.com/api/health
```

Debe devolver `"cookies_loaded": true`.

La app usa una copia temporal del archivo, así que `cookies.txt` no se modifica
cuando yt-dlp actualiza su cookie jar.

## Seguridad

`cookies.txt` da acceso a la cuenta de YouTube. No lo subas a Git ni lo
compartas. Si se filtra, cierra la sesión de esa cuenta o cambia la contraseña.
