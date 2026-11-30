"""Deploy file contracts. No Docker required."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

AUDIO_FILTER = (
    "highpass=f=${AUDIO_HIGHPASS_HZ:-200},"
    "agate=threshold=${AUDIO_GATE_THRESHOLD:-0.01}:ratio=${AUDIO_GATE_RATIO:-10}"
    ":attack=${AUDIO_GATE_ATTACK_MS:-5}:release=${AUDIO_GATE_RELEASE_MS:-150}"
    ":range=${AUDIO_GATE_RANGE:-0.002},"
    "acompressor=threshold=${AUDIO_COMP_THRESHOLD:-0.1}:ratio=${AUDIO_COMP_RATIO:-6}"
    ":attack=${AUDIO_COMP_ATTACK_MS:-10}:release=${AUDIO_COMP_RELEASE_MS:-200}"
    ":makeup=${AUDIO_COMP_MAKEUP:-4}"
)
AUDIO_FILTER_DEFAULT = (
    "highpass=f=200,"
    "agate=threshold=0.01:ratio=10:attack=5:release=150:range=0.002,"
    "acompressor=threshold=0.1:ratio=6:attack=10:release=200:makeup=4"
)
# G.711 for WebRTC (8 kHz / 20 ms), AAC 48 kHz for VLC/MPlayer.
AUDIO_SPLIT = (
    ",asplit=2[g1][g2];[g1]aresample=8000:async=1,asetnsamples=n=160[pcmu];"
    "[g2]aresample=48000:async=1[aac]"
)
AUDIO_ENV = (
    "AUDIO_HIGHPASS_HZ",
    "AUDIO_GATE_THRESHOLD",
    "AUDIO_GATE_RATIO",
    "AUDIO_GATE_ATTACK_MS",
    "AUDIO_GATE_RELEASE_MS",
    "AUDIO_GATE_RANGE",
    "AUDIO_COMP_THRESHOLD",
    "AUDIO_COMP_RATIO",
    "AUDIO_COMP_ATTACK_MS",
    "AUDIO_COMP_RELEASE_MS",
    "AUDIO_COMP_MAKEUP",
)


def test_compose_yaml_builds_locally_with_host_network():
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "network_mode: host" in text
    assert "build: ./app" in text
    assert "bluenviron/mediamtx" in text
    assert "${MEDIAMTX_TAG:-1-ffmpeg}" in text
    assert "SCANNER_IP" in text
    assert "SCANNER_RTSP_IP" in text
    assert "LOG_LEVEL" in text
    assert "${LOG_LEVEL:-INFO}" in text
    assert "rtsp://${SCANNER_RTSP_IP" in text
    assert "./mediamtx.yml:/mediamtx.yml:ro" in text
    assert "MTX_PATHS_RAW_SOURCE" in text
    assert "MTX_PATHS_RAW_RUNONAVAILABLE" in text
    assert AUDIO_FILTER in text
    assert "MTX_PATHS_SCANNER_SOURCE" not in text
    mtx = (ROOT / "mediamtx.yml").read_text(encoding="utf-8")
    assert "rtsp: true" in mtx
    assert ":8554" in mtx
    assert "rtspTransports: [tcp]" in mtx
    assert "hlsVariant: mpegts" in mtx
    assert "readTimeout: 30s" in mtx
    assert "writeTimeout: 30s" in mtx


def test_mediamtx_gates_and_compresses_before_scanner_path():
    mtx = (ROOT / "mediamtx.yml").read_text(encoding="utf-8")
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "\n  raw:" in mtx
    assert "runOnAvailable:" in mtx
    assert "runOnAvailableRestart: yes" in mtx
    assert AUDIO_FILTER_DEFAULT in mtx
    assert AUDIO_SPLIT in mtx
    assert "filter_complex" in mtx
    assert "ffmpeg" in mtx
    assert "pcm_mulaw" in mtx
    assert "-c:a aac" in mtx
    assert "rtsp://127.0.0.1:8554/raw" in mtx
    assert "rtsp://127.0.0.1:8554/scanner" in mtx
    assert "rtsp://127.0.0.1:8554/player" in mtx
    assert "\n  player:" in mtx
    assert mtx.count("source: publisher") >= 2
    assert "dynaudnorm" not in mtx
    assert "loudnorm" not in mtx
    assert "MTX_PATHS_RAW_SOURCE" in compose
    assert AUDIO_FILTER in compose
    assert AUDIO_SPLIT in compose
    assert "filter_complex" in compose
    assert "-c:a aac" in compose
    assert "rtsp://127.0.0.1:8554/player" in compose
    assert "1-ffmpeg" in env_example
    for name in AUDIO_ENV:
        assert name in env_example, name
        assert f"${{{name}:-" in compose, name


def test_portainer_stack_pulls_published_image():
    text = (ROOT / "portainer-stack.yml").read_text(encoding="utf-8")
    env = (ROOT / "portainer-stack.env.example").read_text(encoding="utf-8")
    # MediaMTX is host-networked so Uniden's dynamic RTP ports reach it.
    # The app keeps a published port. Uniden rejects interleaved TCP.
    assert text.count("network_mode: host") == 1
    assert "${APP_PORT:-8080}:8080" in text
    assert "8554:8554" not in text
    assert "8189:8189/udp" not in text
    assert "MTX_READTIMEOUT: 30s" in text
    assert "MTX_WRITETIMEOUT: 30s" in text
    assert "RTSPTRANSPORT: tcp" not in text
    assert "RTSPTRANSPORT: udp" in text
    assert "MTX_RTSPTRANSPORTS: tcp" in text
    assert "MTX_HLSVARIANT: mpegts" in text
    assert 'MTX_RTSP: "yes"' in text
    assert "8554" in text
    assert "DOCKER_HUB_REGISTRY_USERNAME" in text
    assert "IMAGE_TAG" in text
    assert "scanhead" in text
    assert "bluenviron/mediamtx" in text
    assert "${MEDIAMTX_TAG:-1-ffmpeg}" in text
    assert "MTX_PATHS_RAW_SOURCE" in text
    assert "MTX_PATHS_RAW_RUNONAVAILABLE" in text
    assert "MTX_PATHS_RAW_RUNONAVAILABLERESTART" in text
    assert AUDIO_FILTER in text
    assert "pcm_mulaw" in text
    assert AUDIO_SPLIT in text
    assert "-c:a aac" in text
    assert "rtsp://127.0.0.1:8554/player" in text
    assert "MTX_PATHS_SCANNER_SOURCE: publisher" in text
    assert "MTX_PATHS_PLAYER_SOURCE: publisher" in text
    for name in AUDIO_ENV:
        assert name in env, name
        assert f"${{{name}:-" in text, name
    assert "au:scanner.au" in text
    # Uniden OPTIONS returns 400 if the RTSP URL host is a DNS name.
    assert "SCANNER_RTSP_IP" in text
    assert "rtsp://${SCANNER_RTSP_IP" in text
    assert "SCANNER_IP" in env
    assert "SCANNER_RTSP_IP" in env
    assert "LOG_LEVEL" in text
    assert "${LOG_LEVEL:-INFO}" in text
    assert "LOG_LEVEL" in env
    assert "derpmhichurp" in env
    assert "IMAGE_TAG=latest" in env
    assert "WEBRTC_HOST" in env
    assert "MEDIAMTX_TAG=1-ffmpeg" in env


def test_scanner_listen_backs_off_when_playlist_missing():
    text = (ROOT / "scripts" / "scanner-listen.sh").read_text(encoding="utf-8")
    assert "SCANNER_LISTEN_MAX_DELAY" in text
    assert "curl" in text
    assert "http_code" in text or "HTTP" in text
    assert "retry in" in text
    assert "DELAY=" in text
    assert "* 2" in text or "DELAY * 2" in text
    assert "sleep 2" not in text or "MAX_DELAY" in text


def test_docker_image_bakes_scanhead_version():
    dockerfile = (ROOT / "app" / "Dockerfile").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "docker-build.yml").read_text(encoding="utf-8")
    assert "ARG SCANHEAD_VERSION" in dockerfile
    assert "ENV SCANHEAD_VERSION" in dockerfile
    assert "SCANHEAD_VERSION" in workflow
