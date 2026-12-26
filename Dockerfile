FROM python:3.13-slim-trixie AS base

RUN sed -i 's|http://deb.debian.org/|https://deb.debian.org/|g' /etc/apt/sources.list.d/debian.sources

FROM base AS build

ENV VIRTUAL_ENV=/opt/venv \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN python -m venv --without-pip "$VIRTUAL_ENV"

WORKDIR /build
COPY requirements.txt .
RUN python -m pip --python "$VIRTUAL_ENV" install --require-hashes --only-binary=:all: -r requirements.txt \
    && python -m pip --python "$VIRTUAL_ENV" check

# Use the Debian security repositories for source and binary packages alike.
# The desktop FFmpeg package also installs graphics, Kerberos and Speex libraries.
FROM base AS media
WORKDIR /src
RUN sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update --error-on=any \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
        build-essential nasm pkg-config libmp3lame-dev libopus-dev libssl-dev zlib1g-dev \
    && apt-get -o Acquire::Retries=3 source ffmpeg

# Keep FFprobe and stream-copy support for yt-dlp. The player converts local
# audio to MP3; it does not need a display, capture devices or video encoders.
RUN cd ffmpeg-*/ \
    && ./configure --disable-autodetect --disable-doc --disable-debug --disable-ffplay \
        --enable-shared --disable-static --enable-version3 --enable-openssl --enable-zlib \
        --enable-libmp3lame --enable-libopus --disable-everything \
        --enable-protocol=file,pipe,fd,http,https,httpproxy,tcp,tls,crypto,data \
        --enable-demuxer=aac,ac3,aiff,asf,concat,flac,hls,matroska,mov,mp3,mpegts,ogg,wav \
        --enable-muxer=adts,flac,ipod,matroska,mov,mp3,mp4,mpegts,null,ogg,opus,wav,webm \
        --enable-parser=aac,aac_latm,ac3,flac,h264,hevc,mpegaudio,opus,vorbis,vp9 \
        --enable-bsf=aac_adtstoasc,h264_mp4toannexb,hevc_mp4toannexb,extract_extradata \
        --enable-decoder=aac,aac_latm,ac3,alac,eac3,flac,libopus,mp2,mp3,mp3float,opus,vorbis,wmav1,wmav2 \
        --enable-decoder=pcm_s16le,pcm_s16be,pcm_s24le,pcm_s24be,pcm_s32le,pcm_u8,pcm_f32le \
        --enable-encoder=aac,flac,libmp3lame,libopus,pcm_s16le \
        --enable-indev=lavfi --enable-filter=aformat,anull,anullsrc,aresample,atrim,sine \
    && make -j4 \
    && make DESTDIR=/out install-libs install-progs \
    && mkdir -p /out/usr/local/share/doc/ffmpeg \
    && cp COPYING.LGPLv3 LICENSE.md /src/ffmpeg_* /out/usr/local/share/doc/ffmpeg/

FROM base AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    DB_PATH=/app/data/music.db

WORKDIR /app

RUN /usr/local/bin/python -m pip uninstall -y pip \
    && apt-get -o Acquire::Retries=3 update --error-on=any \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends libmp3lame0 libopus0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=media /out/usr/local/ /usr/local/
# CPython also ships a separate pip wheel for bootstrapping new environments.
RUN rm -rf /usr/local/lib/python*/ensurepip && ldconfig

COPY --from=build /opt/venv /opt/venv
COPY backend ./backend
COPY bot ./bot
COPY frontend ./frontend
COPY config.py main.py ./

RUN mkdir -p /app/data /tmp/tg-music-audio-cache \
    && chown 10001:10001 /app/data /tmp/tg-music-audio-cache

USER 10001:10001

RUN test ! -w /app && test ! -w /app/main.py \
    && test -w /app/data && test -w /tmp/tg-music-audio-cache \
    && python -c "import main, importlib.util; assert importlib.util.find_spec('pip') is None" \
    && /usr/local/bin/python -c "from importlib.util import find_spec; assert not any(map(find_spec, ('pip', 'ensurepip')))"

# Test the installed binaries and codecs in the final image, including shared libraries.
RUN ffmpeg -v error -f lavfi -i anullsrc=r=48000:cl=stereo -t 0.2 -c:a libopus /tmp/check.webm \
    && ffmpeg -v error -protocol_whitelist file -i /tmp/check.webm -vn -c:a libmp3lame /tmp/check.mp3 \
    && test "$(ffprobe -v error -show_entries stream=codec_name -of csv=p=0 /tmp/check.mp3)" = mp3 \
    && rm -f /tmp/check.webm /tmp/check.mp3

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8080') + '/health', timeout=3).read()"

# One process runs the API, Mini App, and optional Telegram bot polling.
CMD ["python", "main.py"]
