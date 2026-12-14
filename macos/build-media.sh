#!/bin/bash
set -euo pipefail

build_dir=${1:?Pass the directory for media sources and compiled tools}
mkdir -p "$build_dir"
cd "$build_dir"
build_dir=$PWD
export MACOSX_DEPLOYMENT_TARGET=${MACOSX_DEPLOYMENT_TARGET:-13.0}
jobs=${BUILD_JOBS:-$(sysctl -n hw.ncpu)}

fetch() {
  local file=$1 url=$2 checksum=$3
  if [[ ! -f "$file" ]]; then curl --fail --silent --show-error --location --output "$file" "$url"; fi
  printf '%s  %s\n' "$checksum" "$file" | shasum -a 256 -c -
}

fetch ffmpeg-8.1.2.tar.xz https://ffmpeg.org/releases/ffmpeg-8.1.2.tar.xz \
  464beb5e7bf0c311e68b45ae2f04e9cc2af88851abb4082231742a74d97b524c
fetch lame-3.100.tar.gz https://deb.debian.org/debian/pool/main/l/lame/lame_3.100.orig.tar.gz \
  ddfe36cab873794038ae2c1210557ad34857a4b6bdc515785d1da9e175b1da1e

tar -xf lame-3.100.tar.gz
(
  cd lame-3.100
  CFLAGS="-O2 -Wno-error=implicit-function-declaration" ./configure \
    --prefix="$build_dir/lame-prefix" --disable-frontend --disable-shared --enable-static
  make -j "$jobs"
  make install
)

tar -xf ffmpeg-8.1.2.tar.xz
(
  cd ffmpeg-8.1.2
  ./configure --prefix="$build_dir/media" --disable-gpl --disable-nonfree \
    --disable-autodetect --disable-asm --disable-everything --disable-doc --disable-debug \
    --disable-network --disable-ffplay --enable-ffmpeg --enable-ffprobe --enable-libmp3lame --enable-zlib \
    --enable-protocol=file,pipe \
    --enable-demuxer=wav,aiff,mp3,flac,concat,ffmetadata,mov,image2,png_pipe,jpeg_pipe \
    --enable-muxer=wav,pcm_s16le,mp3,flac,ipod,mp4 \
    --enable-decoder=pcm_s16le,pcm_s16be,pcm_f32le,pcm_s24le,pcm_s32le,mp3,aac,flac,png,mjpeg \
    --enable-encoder=pcm_s16le,libmp3lame,aac,flac,mjpeg --enable-parser=mpegaudio,aac,flac,png,mjpeg \
    --enable-filter=aresample,aformat,anull,format,null,loudnorm,scale \
    --enable-swscale --enable-swresample \
    --extra-cflags="-I$build_dir/lame-prefix/include" \
    --extra-ldflags="-L$build_dir/lame-prefix/lib"
  make -j "$jobs"
  make install
)
