#!/usr/bin/env bash
# Reduce el peso de los MP3 que ya tienes en la biblioteca.
#
# Uso:
#   scripts/compress-mp3.sh                 # usa $MUSIC_DIR o ~/Music
#   scripts/compress-mp3.sh /ruta/musica    # carpeta concreta
#   DRY=1 scripts/compress-mp3.sh           # solo muestra qué haría
#   MP3_BITRATE=96k scripts/compress-mp3.sh # baja aún más el peso
#
# Solo toca archivos por encima de THRESHOLD kbps (160 por defecto).
# Conserva título, artista, álbum y carátula. Reemplaza el archivo original
# de forma atómica: si ffmpeg falla, el original queda intacto.
#
# Nota: es una recodificación con pérdida. 128k se escucha bien en móvil,
# pero no es reversible. Haz una copia si tienes archivos muy valiosos.

set -euo pipefail

MUSIC_DIR="${1:-${MUSIC_DIR:-$HOME/Music}}"
BITRATE="${MP3_BITRATE:-128k}"
THRESHOLD="${THRESHOLD:-160}"   # kbps
DRY="${DRY:-0}"

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    echo "Faltan ffmpeg/ffprobe. Instálalos primero." >&2
    exit 1
fi

if [ ! -d "$MUSIC_DIR" ]; then
    echo "No existe la carpeta: $MUSIC_DIR" >&2
    exit 1
fi

echo "Carpeta : $MUSIC_DIR"
echo "Bitrate : $BITRATE (solo archivos > ${THRESHOLD}k)"
[ "$DRY" = "1" ] && echo "Modo    : simulación (no modifica nada)"
echo

count=0
saved=0

while IFS= read -r -d '' f; do
    br=$(ffprobe -v error -select_streams a:0 \
        -show_entries stream=bit_rate -of default=nw=1:nk=1 "$f" 2>/dev/null || true)
    if [ -z "$br" ] || [ "$br" = "N/A" ]; then
        br=$(ffprobe -v error -show_entries format=bit_rate \
            -of default=nw=1:nk=1 "$f" 2>/dev/null || true)
    fi
    case "$br" in
        ''|*[!0-9]*) continue ;;
    esac

    br_k=$((br / 1000))
    if [ "$br_k" -le "$THRESHOLD" ]; then
        continue
    fi

    size=$(stat -c %s "$f")
    tmp="${f%.mp3}.tmp.mp3"
    echo "[$br_k kbps] $f"

    if [ "$DRY" = "1" ]; then
        approx=$((size * THRESHOLD / br_k))
        saved=$((saved + size - approx))
        count=$((count + 1))
        continue
    fi

    if ffmpeg -nostdin -hide_banner -loglevel error -y -i "$f" \
        -map 0:a:0 -map 0:v? -map_metadata 0 -map_chapters 0 \
        -c:a libmp3lame -b:a "$BITRATE" -c:v copy \
        -id3v2_version 3 "$tmp" && [ -s "$tmp" ]; then
        new_size=$(stat -c %s "$tmp")
        chmod --reference="$f" "$tmp" 2>/dev/null || true
        mv -f "$tmp" "$f"
        saved=$((saved + size - new_size))
        count=$((count + 1))
        echo "    ${size} -> ${new_size} bytes"
    else
        rm -f "$tmp"
        echo "    ERROR: se conserva el original" >&2
    fi
done < <(find "$MUSIC_DIR" -type f -iname '*.mp3' -print0)

echo
echo "Archivos procesados: $count"
awk -v s="$saved" 'BEGIN {printf "Ahorro aproximado : %.1f MB\n", s/1048576}'
