import io
import re
import threading
import time
import wave
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hashlib import md5

import numpy as np
import pytest
from pydantic import SecretStr

from track_seeds.config import SeedsConfig, SpeakerConfig, VoiceConfig
from track_seeds.events import SeedsLevelChanged
from track_seeds.voice import Announcer, HikvisionSpeaker, SpeakerError, compose, in_hours, phrase_for
from track_seeds.voice.announcer import _Job
from track_seeds.voice.audio import alaw_encode, read_wav, resample, ulaw_encode, wav_bytes


# --- G.711: сверка с построчной реализацией из g711.c ---

def ulaw_reference(sample: int) -> int:
    exp_lut = [0] * 2 + [1] * 2 + [2] * 4 + [3] * 8 + [4] * 16 + [5] * 32 + [6] * 64 + [7] * 128
    sign = 0x80 if sample < 0 else 0
    if sign:
        sample = -sample
    sample = min(sample, 32635) + 0x84
    exponent = exp_lut[(sample >> 7) & 0xFF]
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def alaw_reference(pcm: int) -> int:
    seg_end = [0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF]
    pcm >>= 3
    if pcm >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        pcm = -pcm - 1
    seg = next((i for i, end in enumerate(seg_end) if pcm <= end), 8)
    if seg >= 8:
        return 0x7F ^ mask
    value = seg << 4 | ((pcm >> 1) if seg < 2 else (pcm >> seg)) & 0x0F
    return value ^ mask


def test_g711_matches_reference_for_all_16bit_values():
    pcm = np.arange(-32768, 32768, 7, dtype=np.int32)
    samples = (pcm / 32767).astype(np.float32)
    quantized = (np.clip(samples, -1, 1) * 32767).astype(np.int32)  # как to_pcm16
    assert list(ulaw_encode(samples)) == [ulaw_reference(int(v)) for v in quantized]
    assert list(alaw_encode(samples)) == [alaw_reference(int(v)) for v in quantized]
    assert ulaw_encode(np.zeros(1, np.float32)) == b"\xff"
    assert alaw_encode(np.zeros(1, np.float32)) == b"\xd5"


def test_resample_keeps_duration_and_pitch():
    rate = 22050
    t = np.arange(rate) / rate
    tone = np.sin(2 * np.pi * 440 * t).astype(np.float32)
    out = resample(tone, rate, 8000)
    assert out.size == 8000
    spectrum = np.abs(np.fft.rfft(out))
    assert abs(np.argmax(spectrum) * 8000 / out.size - 440) < 2


def test_wav_roundtrip():
    samples = np.sin(np.linspace(0, 50, 1000)).astype(np.float32) * 0.5
    back, rate = read_wav(wav_bytes(samples, 16000))
    assert rate == 16000 and np.allclose(back, samples, atol=1e-3)


# --- что и когда говорить ---

def seeds_event(level: str, previous: str | None = "ok", reminder: int = 0, **kw) -> SeedsLevelChanged:
    return SeedsLevelChanged(camera="Мельница", camera_id="cam", level=level, previous=previous, duration_s=60,
                             reminder=reminder, **kw)


def test_phrase_for_levels():
    rules = SeedsConfig(say_empty="Пусто!", say_low="Мало", say_refill="", say_reminders=False)
    assert phrase_for(seeds_event("empty"), rules) == "Пусто!"
    assert phrase_for(seeds_event("empty", "empty", reminder=1), rules) == ""
    assert phrase_for(seeds_event("low"), rules) == "Мало"
    assert phrase_for(seeds_event("ok", "empty"), rules) == ""
    assert phrase_for(seeds_event("unknown"), rules) == ""
    assert phrase_for(seeds_event("stopped"), rules) == ""
    assert phrase_for(seeds_event("stopped"), SeedsConfig(say_stopped="Стоит")) == "Стоит"


def test_in_hours_including_overnight():
    assert in_hours("", datetime(2026, 1, 1, 3, 0))
    assert in_hours("08:00-20:00", datetime(2026, 1, 1, 8, 0))
    assert not in_hours("08:00-20:00", datetime(2026, 1, 1, 20, 0))
    assert in_hours("22:00-06:00", datetime(2026, 1, 1, 23, 30))
    assert not in_hours("22:00-06:00", datetime(2026, 1, 1, 12, 0))
    with pytest.raises(ValueError):
        SeedsConfig(voice_hours="с утра")


def test_compose_repeats_with_chime_and_volume():
    speech = np.ones(22050, np.float32) * 0.1
    once, rate = compose(speech, 22050, VoiceConfig(chime=False, pause_s=0), 1)
    twice, _ = compose(speech, 22050, VoiceConfig(chime=True, pause_s=1, volume=0.5), 2)
    assert once.size == 22050 and twice.size > 3 * 22050
    assert np.max(np.abs(twice)) == pytest.approx(0.475, abs=0.01)


class FakeSpeaker:
    def __init__(self, name: str, error: str | None = None):
        self.name = name
        self.error = error
        self.played: list[int] = []

    def play(self, samples, rate, stop=None):
        if self.error:
            raise SpeakerError(self.error)
        self.played.append(samples.size)


class FakeSynth:
    def __init__(self):
        self.texts: list[str] = []

    def synthesize(self, text):
        self.texts.append(text)
        return np.zeros(2205, np.float32), 22050


def test_announcer_plays_on_all_speakers_and_reports(monkeypatch):
    speakers = {"a": FakeSpeaker("Комната отдыха"), "b": FakeSpeaker("Цех", error="нет связи")}
    synth = FakeSynth()
    rules = SeedsConfig(say_times=2, beep_every_s=0, siren_s=0)
    results = []
    announcer = Announcer(lambda: synth, lambda: VoiceConfig(), lambda cid: (rules, list(speakers.values())),
                          on_result=lambda *r: results.append(r))
    announcer.start()
    try:
        announcer.handle(seeds_event("empty"))
        announcer.handle(seeds_event("ok", "empty"))  # фраза для «досыпали» пустая — молчим
        announcer.handle(seeds_event("empty", quiet=True))
        deadline = time.time() + 5
        while len(results) < 2 and time.time() < deadline:
            time.sleep(0.01)
    finally:
        announcer.stop()
    assert synth.texts == [rules.say_empty]
    assert len(speakers["a"].played) == 1
    assert sorted((r[1], r[2], r[3]) for r in results) == [
        ("динамик «Комната отдыха»", True, None), ("динамик «Цех»", False, "нет связи")]


def test_announcer_respects_hours():
    hour = datetime.now().hour
    rules = SeedsConfig(voice_hours=f"{(hour + 2) % 24:02d}:00-{(hour + 3) % 24:02d}:00")
    announcer = Announcer(FakeSynth, VoiceConfig, lambda cid: (rules, [FakeSpeaker("A")]))
    announcer.handle(seeds_event("empty"))
    assert announcer._queue.empty()


# --- динамик Hikvision против имитатора ISAPI ---

@dataclass
class FakeCamera:
    url_host: str = ""
    port: int = 0
    codec: str = "G.711ulaw"
    password: str = "secret"
    requests: list[tuple[str, str]] = field(default_factory=list)
    audio: bytes = b""
    audio_seconds: float = 0.0
    unauthorized: int = 0


@pytest.fixture
def camera() -> Iterator[FakeCamera]:
    state = FakeCamera()
    nonce = "abc123"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            if not header.startswith("Digest "):
                return False
            p = dict(re.findall(r'(\w+)="?([^",]*)"?', header[7:]))
            ha1 = md5(f"admin:cam:{state.password}".encode()).hexdigest()
            ha2 = md5(f"{self.command}:{p['uri']}".encode()).hexdigest()
            expected = md5(f"{ha1}:{nonce}:{p['nc']}:{p['cnonce']}:{p['qop']}:{ha2}".encode()).hexdigest()
            return p.get("response") == expected and p["uri"] == self.path

        def _reply(self, status: int, body: bytes = b"", extra: dict | None = None):
            self.send_response(status)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle(self):
            started = time.monotonic()
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b""
            if not self._authorized():
                state.unauthorized += 1
                self._reply(401, extra={"WWW-Authenticate": f'Digest realm="cam", nonce="{nonce}", qop="auth"'})
                return
            path = self.path.split("?")[0]
            state.requests.append((self.command, self.path))
            if path.endswith("/channels/1") and self.command == "GET":
                xml = (f'<TwoWayAudioChannel xmlns="http://www.hikvision.com/ver20/XMLSchema"><id>1</id>'
                       f"<enabled>false</enabled><audioCompressionType>{state.codec}</audioCompressionType>"
                       "</TwoWayAudioChannel>").encode()
                self._reply(200, xml)
            elif path.endswith("/open"):
                self._reply(200, b'<TwoWayAudioSession xmlns="urn:x"><sessionId>s42</sessionId></TwoWayAudioSession>')
            elif path.endswith("/audioData"):
                state.audio = body
                state.audio_seconds = time.monotonic() - started
                self._reply(200, b"<ResponseStatus/>")
            elif path.endswith("/close"):
                self._reply(200, b"<ResponseStatus/>")
            else:
                self._reply(404)

        do_GET = do_PUT = _handle

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield state
    server.shutdown()


def speaker_for(camera: FakeCamera, password: str = "secret") -> HikvisionSpeaker:
    return HikvisionSpeaker(SpeakerConfig(id="s", name="Комната отдыха", host="127.0.0.1", port=camera.port,
                                          username="admin", password=SecretStr(password), timeout_s=5))


def test_hikvision_two_way_audio_session(camera):
    speaker = speaker_for(camera)
    second = np.sin(np.linspace(0, 2000, 8000)).astype(np.float32) * 0.5
    started = time.monotonic()
    speaker.play(second, 8000)
    elapsed = time.monotonic() - started
    commands = [(m, p.split("/channels/1")[-1]) for m, p in camera.requests]
    assert commands == [("GET", ""), ("PUT", "/open"), ("PUT", "/audioData?sessionId=s42"),
                        ("PUT", "/close?sessionId=s42")]
    assert len(camera.audio) == 8000  # 1 с G.711 = 8000 байт
    assert camera.audio == ulaw_encode(second)
    assert camera.audio_seconds > 0.6  # звук отдан в темпе воспроизведения, а не разом
    assert elapsed >= 1.0  # и дождались, пока камера доиграет


def test_hikvision_alaw_and_unsupported_codec(camera):
    camera.codec = "G.711alaw"
    speaker_for(camera).play(np.zeros(800, np.float32), 8000)
    assert camera.audio == alaw_encode(np.zeros(800, np.float32))
    camera.codec = "G.726"
    with pytest.raises(SpeakerError, match="G.711ulaw"):
        speaker_for(camera).play(np.zeros(800, np.float32), 8000)


def test_hikvision_wrong_password_is_not_retried(camera):
    speaker = speaker_for(camera, password="wrong")
    with pytest.raises(SpeakerError, match="пароль"):
        speaker.play(np.zeros(800, np.float32), 8000)
    attempts = camera.unauthorized
    with pytest.raises(SpeakerError, match="повторных попыток не будет"):
        speaker.play(np.zeros(800, np.float32), 8000)
    assert camera.unauthorized == attempts  # камеру больше не дёргаем — иначе она заблокирует IP
    assert attempts <= 2


def test_hikvision_unreachable():
    speaker = HikvisionSpeaker(SpeakerConfig(id="s", host="127.0.0.1", port=1, timeout_s=1, password=SecretStr("x")))
    with pytest.raises(SpeakerError, match="нет связи"):
        speaker.probe()


def test_hikvision_without_password_never_contacts_camera(camera):
    speaker = HikvisionSpeaker(SpeakerConfig(id="s", host="127.0.0.1", port=camera.port, timeout_s=1))
    with pytest.raises(SpeakerError, match="не задан пароль"):
        speaker.play(np.zeros(800, np.float32), 8000)
    assert camera.unauthorized == 0 and camera.requests == []


def test_one_speaker_in_two_presets_plays_one_phrase_at_a_time(camera):
    """Обе мельницы говорят в одну камеру в комнате отдыха — сессии идут по очереди, а не вместе."""
    first, second = speaker_for(camera), speaker_for(camera)  # два пресета, один и тот же динамик
    errors = []

    def play(s):
        try:
            s.play(np.zeros(4000, np.float32), 8000)
        except SpeakerError as e:
            errors.append(str(e))

    threads = [threading.Thread(target=play, args=(s,)) for s in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    paths = [p.split("/channels/1")[-1].split("?")[0] for _, p in camera.requests]
    # open → audioData → close одной сессии, затем другой — без перекрытия
    sessions = [x for x in paths if x in ("/open", "/close")]
    assert sessions == ["/open", "/close", "/open", "/close"]


# --- Vosk: текст, словарь ударений, скачивание, выбор движка ---

def test_numbers_are_read_as_words():
    from track_seeds.voice.vosk import number_words, prepare_text

    assert [number_words(n) for n in (0, 2, 12, 21, 40, 105, 1000, 2005, 11000, 22101)] == [
        "ноль", "два", "двенадцать", "двадцать один", "сорок", "сто пять", "одна тысяча", "две тысячи пять",
        "одиннадцать тысяч", "двадцать две тысячи сто один"]
    assert prepare_text("Мельница 2, стоит 15 минут (cam)!") == "Мельница два, стоит пятнадцать минут ()!"


def test_stress_dictionary_lookup(tmp_path):
    from track_seeds.voice.vosk import lookup

    dictionary = tmp_path / "dictionary"
    dictionary.write_text("семена 0.09 sj e0 mj e1 n a0\nсемена 1 sj e0 mj e0 n a1\nсеменами 1 x\n"
                          "мельнице 1 mj e1 lj nj i0 c e0\n", encoding="utf-8")
    found = lookup(dictionary, "В мельнице закончились семена, сем+ена. Жёлоб, дом!")
    assert found["семена"] == "sj e0 mj e0 n a1"  # самый частый вариант: семена́
    assert found["мельнице"] == "mj e1 lj nj i0 c e0"
    assert "o1" in found["жёлоб"] and "o1" in found["дом"]  # нет в словаре: ударение на «ё» / единственную гласную
    assert "закончились" not in found and "сем+ена" not in found and "семенами" not in found


def test_engine_follows_the_chosen_voice(tmp_path, monkeypatch):
    from track_seeds.voice import Synthesizer, tts

    monkeypatch.setattr(tts, "espeak_installed", lambda: True)
    monkeypatch.setattr(tts, "piper_installed", lambda: True)
    monkeypatch.setattr(tts, "vosk_installed", lambda: True)

    def engine(**kw) -> str:
        return Synthesizer(VoiceConfig(**kw), tmp_path, tmp_path / "cache").engine

    assert engine() == "vosk" and engine(voice="ru_RU-denis-medium") == "piper"
    assert engine(engine="espeak") == "espeak"
    assert VoiceConfig(engine="piper").engine == "auto"  # старые настройки читаются
    monkeypatch.setattr(tts, "vosk_installed", lambda: False)
    assert engine() == "espeak"


@pytest.fixture
def model_server() -> Iterator[dict[str, bytes]]:
    files: dict[str, bytes] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = files.get(self.path.lstrip("/"))
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    files["_url"] = f"http://127.0.0.1:{server.server_port}/{{}}".encode()
    yield files
    server.shutdown()


def test_vosk_download_checks_hashes_and_compresses_bert(tmp_path, monkeypatch, model_server):
    from hashlib import sha256

    from track_seeds.voice import download_voice, vosk

    names = ["config.json", "bert/vocab.txt", "dictionary", "model.onnx", "bert/model.onnx"]
    model_server.update({name: f"<{name}>".encode() for name in names})
    monkeypatch.setattr(vosk, "_URL", model_server["_url"].decode())
    monkeypatch.setattr(vosk, "_FILES", {name: sha256(f"<{name}>".encode()).hexdigest() for name in names})
    quantized = []
    monkeypatch.setattr(vosk, "_quantize", lambda src, dst: (quantized.append(src.read_bytes()),
                                                             dst.write_bytes(b"int8")))
    monkeypatch.setenv("VOICES_DIR", str(tmp_path / "voices"))

    model_server["dictionary"] = b"tampered"
    with pytest.raises(RuntimeError, match="dictionary скачался повреждённым"):
        download_voice("vosk-female-2", tmp_path / "models")
    assert not (tmp_path / "voices" / vosk.MODEL / "dictionary").exists()

    model_server["dictionary"] = b"<dictionary>"
    root = download_voice("vosk-female-2", tmp_path / "models")
    assert root == tmp_path / "voices" / vosk.MODEL and vosk.downloaded(tmp_path / "voices")
    assert quantized == [b"<bert/model.onnx>"] and not (root / "bert/model.onnx").exists()
    model_server.clear()  # всё уже есть — сеть не нужна
    assert download_voice("vosk-male-1", tmp_path / "models") == root


def test_voice_missing_from_image_downloads_into_data(tmp_path, monkeypatch, model_server):
    """Docker: папка голосов из образа только для чтения — голос, выбранный на сервере, докачивается в data/."""
    import os

    from track_seeds.voice import download_voice, vosk
    from track_seeds.voice.tts import voices_dir

    image, data = tmp_path / "image-voices", tmp_path / "data" / "voices"
    (image / vosk.MODEL).mkdir(parents=True)
    for name in ("config.json", "bert/vocab.txt", "dictionary", "model.onnx", "bert/model.int8.onnx"):
        (image / vosk.MODEL / name).parent.mkdir(parents=True, exist_ok=True)
        (image / vosk.MODEL / name).write_bytes(b"x")
    os.chmod(image, 0o555)  # как в образе: писать нельзя
    monkeypatch.setenv("VOICES_DIR", str(image))
    monkeypatch.setenv("VOICES_DOWNLOAD_DIR", str(data))
    model_server.update({"ru_RU-denis-medium.onnx": b"onnx", "ru_RU-denis-medium.onnx.json": b"{}"})
    monkeypatch.setattr("track_seeds.voice.tts._VOICE_URL", model_server["_url"].decode().replace("{}", "{voice}{ext}"))
    try:
        assert voices_dir(tmp_path, "vosk-female-1") == image  # vosk вшит в образ — не качается заново
        assert download_voice("vosk-male-1", tmp_path) == image / vosk.MODEL
        assert download_voice("ru_RU-denis-medium", tmp_path) == data / "ru_RU-denis-medium.onnx"
        assert (data / "ru_RU-denis-medium.onnx").read_bytes() == b"onnx"
        assert voices_dir(tmp_path, "ru_RU-denis-medium") == data
    finally:
        os.chmod(image, 0o755)


def test_vosk_speaks_and_unloads_when_idle(monkeypatch):
    """С настоящей моделью — если она скачана (models/voices); в CI без неё пропускается."""
    from pathlib import Path

    from track_seeds.voice import vosk

    root = Path("models/voices") / vosk.MODEL
    if not vosk.installed() or not vosk.downloaded(root.parent):
        pytest.skip("модель Vosk не скачана")
    monkeypatch.setattr(vosk, "IDLE_UNLOAD_S", 0.2)
    voice = vosk.VoskVoice(root)
    audio, rate = voice.synthesize("Внимание! Мельница 2 остановилась.", "female_0", 1.0)
    assert rate == 22050 and 1 < audio.size / rate < 10 and 0.05 < np.max(np.abs(audio)) <= 1
    assert voice.loaded
    deadline = time.time() + 5
    while voice.loaded and time.time() < deadline:
        time.sleep(0.05)
    assert not voice.loaded
    with pytest.raises(ValueError):
        voice.synthesize("hello 🙂", "female_0", 1.0)


def test_beep_repeats_while_empty_and_stops_when_mill_stops():
    rules = SeedsConfig(beep_every_s=30, say_empty="", siren_s=0)
    speaker = FakeSpeaker("Сервер")
    announcer = Announcer(FakeSynth, VoiceConfig, lambda cid: (rules, [speaker]))

    def beeps():
        jobs = []
        while not announcer._queue.empty():
            jobs.append(announcer._queue.get_nowait())
        return [j for j in jobs if j.text == ""]

    announcer.handle(seeds_event("empty"))
    assert len(beeps()) == 1  # сразу
    now = time.monotonic()
    announcer.beep_due(now + 10)
    assert beeps() == []
    announcer.beep_due(now + 31)
    assert len(beeps()) == 1  # через beep_every_s — снова
    announcer.handle(seeds_event("empty", "empty", reminder=1))
    assert beeps() == []  # напоминание не сбивает ритм
    announcer.handle(seeds_event("stopped", "empty", quiet=True))
    announcer.beep_due(now + 1000)
    assert beeps() == []  # мельница встала — тихо


def test_siren_follows_phrase_and_stops_on_refill():
    rules = SeedsConfig(siren_s=15)
    announcer = Announcer(FakeSynth, VoiceConfig, lambda cid: (rules, [FakeSpeaker("Сервер")]))
    first = seeds_event("empty")
    announcer.handle(first)
    jobs = [announcer._queue.get_nowait() for _ in range(3)]
    assert [(j.text, j.siren_s) for j in jobs] == [("", 0), (rules.say_empty, 0), ("", 15)]  # гудок, фраза, сирена
    assert not announcer._siren_over(first.camera_id)
    announcer._queue.put_nowait(_Job("", (), 1, None))
    assert not announcer._siren_over(first.camera_id)  # гудок в очереди сирену не обрывает
    announcer._queue.put_nowait(_Job("Другая мельница", (), 1, None))
    assert announcer._siren_over(first.camera_id)  # а фраза — да
    while not announcer._queue.empty():
        announcer._queue.get_nowait()
    announcer.handle(seeds_event("ok", "empty"))
    assert announcer._siren_over(first.camera_id)
    speaker = FakeSpeaker("Сервер")
    assert announcer._play(_Job("", (speaker,), 1, None, first.camera_id, 15)) == {} and speaker.played == []


def test_local_speaker_cuts_sound_when_told_to_stop(monkeypatch):
    import sys

    from track_seeds.voice.speakers import LocalSpeaker
    speaker = LocalSpeaker("Сервер")
    monkeypatch.setattr(speaker, "_unmute", lambda: None)
    monkeypatch.setattr(speaker, "_command", lambda: [sys.executable, "-c", "import time; time.sleep(20)"])
    started = time.monotonic()
    speaker.play(np.zeros(100, np.float32), 22050, lambda: time.monotonic() - started > 0.5)
    assert 0.5 < time.monotonic() - started < 5
    monkeypatch.setattr(speaker, "_command", lambda: [sys.executable, "-c", "import sys; sys.exit('нет карты')"])
    with pytest.raises(SpeakerError):
        speaker.play(np.zeros(100, np.float32), 22050, lambda: False)


def test_beep_sound_plays_without_synthesis():
    synth, speaker = FakeSynth(), FakeSpeaker("Сервер")
    announcer = Announcer(lambda: synth, VoiceConfig, lambda cid: (SeedsConfig(), [speaker]))
    assert announcer._play(_Job("", (speaker,), 1, None)) == {"Сервер": None}
    assert synth.texts == [] and len(speaker.played) == 1


def test_local_speaker_unmutes_card_once(monkeypatch):
    from track_seeds.voice import speakers as mod
    calls = []
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or mod.subprocess.CompletedProcess(cmd, 0, b"", b""))
    speaker = mod.LocalSpeaker("Сервер", "plughw:CARD=PCH,DEV=0")
    speaker.play(np.zeros(100, np.float32), 22050)
    speaker.play(np.zeros(100, np.float32), 22050)
    assert calls[0] == ["amixer", "-q", "-c", "PCH", "sset", "Master", "100%", "unmute"]
    assert ["amixer", "-q", "-c", "PCH", "sset", "Auto-Mute Mode", "Disabled"] in calls
    assert [c[0] for c in calls] == ["amixer"] * 5 + ["aplay", "aplay"]


def test_wav_stereo_is_antiphase():
    """Оба канала играют в полную громкость, правый — в противофазе: синфазный звук колонки на мельнице гасят."""
    samples = np.array([0, 0.5, -1, 1], np.float32)
    with wave.open(io.BytesIO(wav_bytes(samples, 8000, channels=2))) as w:
        assert w.getnchannels() == 2 and w.getnframes() == 4
        left, right = np.frombuffer(w.readframes(4), "<i2").reshape(-1, 2).T
    assert left.tolist() == [0, 16383, -32767, 32767]
    assert right.tolist() == [-v for v in left.tolist()]


def test_loud_raises_quiet_speech_without_clipping():
    from track_seeds.voice.audio import loud
    t = np.arange(22050) / 22050
    speech = (0.1 * np.sin(2 * np.pi * 200 * t)).astype(np.float32)
    speech[100] = 1.0  # редкий пик, по которому раньше нормировалось
    out = loud(speech, 0.95)
    assert np.max(np.abs(out)) <= 0.95 + 1e-6
    assert np.sqrt(np.mean(out ** 2)) > 3 * np.sqrt(np.mean((speech * 0.9) ** 2))
