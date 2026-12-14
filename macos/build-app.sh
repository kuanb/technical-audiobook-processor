#!/bin/bash
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
python=${1:?Use the path to a Python 3.12+ environment with the desktop extra installed}
build_dir=${2:?Pass a directory containing the build-media.sh output}
cd "$build_dir"
build_dir=$PWD
export MACOSX_DEPLOYMENT_TARGET=${MACOSX_DEPLOYMENT_TARGET:-13.0}

target_arch=$("$python" -c 'import platform; print(platform.machine())')
for tool in ffmpeg ffprobe; do
  if ! lipo "$build_dir/media/bin/$tool" -verify_arch "$target_arch"; then
    printf 'Build the media tools for %s before packaging.\n' "$target_arch" >&2
    exit 1
  fi
done
app="$build_dir/Audiobook Studio.app"
contents="$app/Contents"
mkdir -p "$contents/MacOS" "$contents/Resources/media" "$build_dir/StudioIcon.iconset"
cp "$root/macos/Info.plist" "$contents/"

swiftc -target "$target_arch-apple-macosx$MACOSX_DEPLOYMENT_TARGET" -O \
  "$root/macos/Studio.swift" -o "$contents/MacOS/Audiobook Studio"
swiftc -target "$target_arch-apple-macosx$MACOSX_DEPLOYMENT_TARGET" -O \
  "$root/macos/pdf-ocr.swift" -o "$contents/Resources/pdf-ocr"
swiftc "$root/macos/icon.swift" -o "$build_dir/draw-icon"
"$build_dir/draw-icon" "$root/macos/studio-mark.png" "$build_dir/source-icon.png"
for size in 16 32 128 256 512; do
  sips -z "$size" "$size" "$build_dir/source-icon.png" \
    --out "$build_dir/StudioIcon.iconset/icon_${size}x${size}.png" >/dev/null
  sips -z "$((size * 2))" "$((size * 2))" "$build_dir/source-icon.png" \
    --out "$build_dir/StudioIcon.iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$build_dir/StudioIcon.iconset" -o "$contents/Resources/StudioIcon.icns"

metadata=$("$python" -c '
from importlib.metadata import distribution

dist = distribution("technical-audiobook-processor")
metadata = next(path for path in dist.files if path.name == "METADATA")
print(dist.locate_file(metadata))
')
metadata_dir=$(basename "$(dirname "$metadata")")

"$python" -m PyInstaller --noconfirm --onedir --target-architecture "$target_arch" \
  --name studio-server --paths "$root/src" --distpath "$contents/Resources" \
  --workpath "$build_dir/pyinstaller" --specpath "$build_dir" \
  --collect-data audiobook --collect-data certifi --hidden-import pypdf \
  --recursive-copy-metadata pdfplumber \
  --add-data "$metadata:$metadata_dir" \
  --hidden-import uvicorn.loops.asyncio --hidden-import uvicorn.protocols.http.h11_impl \
  --hidden-import uvicorn.lifespan.on "$root/macos/backend.py"

# PyInstaller also collects install metadata when it sees importlib.metadata.version.
rm -f "$contents/Resources/studio-server/_internal/$metadata_dir/direct_url.json"

cp "$build_dir/media/bin/"{ffmpeg,ffprobe} "$contents/Resources/media/"
cp "$build_dir/ffmpeg-8.1.2/COPYING.LGPLv2.1" "$contents/Resources/media/FFmpeg-LICENSE"
cp "$build_dir/lame-3.100/COPYING" "$contents/Resources/media/LAME-LICENSE"
cp "$root/macos/build-media.sh" "$contents/Resources/media/build-media.sh"

codesign --force --deep --sign "${CODESIGN_IDENTITY:--}" "$app"
codesign --verify --deep --strict "$app"
archive="$build_dir/Audiobook-Studio-macOS-$target_arch.zip"
if [[ -f "$archive" ]]; then rm "$archive"; fi
# Package the signed bundle without AppleDouble sidecar files.
ditto -c -k --norsrc --keepParent "$app" "$archive"
archive_check=$(mktemp -d "$build_dir/archive-check.XXXXXX")
trap 'rm -rf -- "$archive_check"' EXIT
unzip -q "$archive" -d "$archive_check"
codesign --verify --deep --strict "$archive_check/Audiobook Studio.app"
printf '%s\n' "$archive"
