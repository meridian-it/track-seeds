"""Голосовые оповещения: события по семенам → фраза → динамики (в отдельном потоке)."""

import logging
import queue
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from ..bus import EventBus
from ..config import SeedsConfig, VoiceConfig, parse_hours
from ..events import Event, SeedsLevelChanged
from .audio import alarm, chime, loud, resample, siren
from .speakers import Speaker, SpeakerError
from .tts import Synthesizer

log = logging.getLogger(__name__)

_RATE = 22050
_SIREN_RATE = 44100  # верхние обертоны сирены на 22050 искажаются


def phrase_for(event: Event, rules: SeedsConfig) -> str:
    """Что сказать вслух по событию; пустая строка — молчать."""
    if not isinstance(event, SeedsLevelChanged):
        return ""
    if event.test:
        return f"Проверка оповещения. {rules.say_empty}" if rules.say_empty else "Проверка оповещения."
    match event.level:
        case "empty" if event.reminder:
            return rules.say_empty if rules.say_reminders else ""
        case "empty":
            return rules.say_empty
        case "low":
            return rules.say_low
        case "unknown":
            return rules.say_unknown
        case "stopped":
            return rules.say_stopped
        case "ok" if event.previous in ("empty", "low"):
            return rules.say_refill
    return ""


def in_hours(hours: str, now: datetime | None = None) -> bool:
    """Попадает ли текущее время в интервал «08:00-20:00» (может переходить через полночь)."""
    if not hours:
        return True
    start, end = parse_hours(hours)
    now = now or datetime.now()
    minute = now.hour * 60 + now.minute
    return start <= minute < end if start <= end else minute >= start or minute < end


def compose(speech: np.ndarray, rate: int, voice: VoiceConfig, times: int) -> tuple[np.ndarray, int]:
    """Сигнал + фраза, повторённая times раз, с паузами; громкость по настройке."""
    speech = resample(speech, rate, _RATE)
    pause = np.zeros(int(voice.pause_s * _RATE), np.float32)
    parts: list[np.ndarray] = [chime(_RATE)] if voice.chime else []
    for i in range(times):
        parts += [speech] if i == 0 else [pause, speech]
    return loud(np.concatenate(parts), 0.95 * voice.volume), _RATE


@dataclass(frozen=True)
class _Job:
    text: str  # пусто — гудок «нет зерна»
    speakers: tuple[Speaker, ...]
    times: int
    event_id: str | None
    camera_id: str = ""
    siren_s: float = 0  # > 0 — сирена: звучит, пока в мельнице camera_id пусто, но не дольше


# (id события или None, канал, успех, ошибка)
type ResultCallback = Callable[[str | None, str, bool, str | None], None]
# id камеры → (правила семян, её динамики); None — камеры нет
type Targets = Callable[[str], tuple[SeedsConfig, list[Speaker]] | None]


class Announcer:
    """Подписчик шины. Синтез и воспроизведение — в своём потоке, чтобы не задерживать уведомления."""

    def __init__(self, synthesizer: Callable[[], Synthesizer], voice: Callable[[], VoiceConfig], targets: Targets,
                 on_result: ResultCallback | None = None) -> None:
        self._synthesizer = synthesizer
        self._voice = voice
        self._targets = targets
        self._on_result = on_result
        self._queue: queue.Queue[_Job | None] = queue.Queue(maxsize=50)
        self._thread: threading.Thread | None = None
        # гудок: id камеры → когда гудеть снова; держится, пока уровень «empty»
        self._beeps: dict[str, float] = {}
        self._empty: set[str] = set()  # камеры, где сейчас «empty», — по ним обрывается сирена
        self._beeps_lock = threading.Lock()
        self._stopping = threading.Event()
        self._siren: threading.Thread | None = None

    def attach(self, bus: EventBus) -> None:
        bus.subscribe(SeedsLevelChanged, self.handle)

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="announcer", daemon=True)
        self._thread.start()
        self._stopping.clear()
        self._siren = threading.Thread(target=self._siren_loop, name="siren", daemon=True)
        self._siren.start()

    def stop(self, timeout: float = 5) -> None:
        self._stopping.set()
        if self._siren is not None:
            self._siren.join(timeout)
            self._siren = None
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join(timeout)
            self._thread = None

    def handle(self, event: SeedsLevelChanged) -> None:
        targets = self._targets(event.camera_id)
        if targets is None:
            return
        rules, speakers = targets
        if not event.test:
            self._track_beep(event)  # и по «тихим» событиям: остановка без уведомления тоже глушит гудок
        if event.quiet:
            return
        text = phrase_for(event, rules)
        siren_s = rules.siren_s if event.level == "empty" and not event.test else 0
        if event.reminder and not rules.say_reminders:
            siren_s = 0
        if not speakers or not (text or siren_s):
            return
        if not event.test and not in_hours(rules.voice_hours):  # проверку с кнопки — в любое время
            log.info("Голосовое оповещение «%s» пропущено: вне часов %s", text, rules.voice_hours)
            return
        try:
            if text:
                self._queue.put_nowait(_Job(text, tuple(speakers), rules.say_times, event.id))
            if siren_s:
                self._queue.put_nowait(_Job("", tuple(speakers), 1, None, event.camera_id, siren_s))
        except queue.Full:
            log.error("Очередь голосовых оповещений переполнена — «%s» пропущено", text)

    def _track_beep(self, event: SeedsLevelChanged) -> None:
        """Пусто (а мельница крутится — иначе уровень «stopped») — гудок сразу и потом каждые beep_every_s."""
        with self._beeps_lock:
            if event.level != "empty":
                self._empty.discard(event.camera_id)
                self._beeps.pop(event.camera_id, None)
                return
            self._empty.add(event.camera_id)
            if event.reminder or event.camera_id in self._beeps:
                return
            self._beeps[event.camera_id] = time.monotonic()  # первый — сразу, перед фразой
        self.beep_due()

    def beep_due(self, now: float | None = None) -> None:
        """Поставить в очередь гудки, которым пора (поток siren зовёт раз в секунду)."""
        now = time.monotonic() if now is None else now
        with self._beeps_lock:
            due = [cid for cid, at in self._beeps.items() if at <= now]
        for camera_id in due:
            targets = self._targets(camera_id)
            every = targets[0].beep_every_s if targets else 0
            with self._beeps_lock:
                if camera_id not in self._beeps:
                    continue  # успели досыпать
                if not every:
                    self._beeps.pop(camera_id)  # гудок выключили / мельницу убрали
                    continue
                self._beeps[camera_id] = now + every
            rules, speakers = targets  # type: ignore[misc]
            if not speakers or not in_hours(rules.voice_hours):
                continue
            try:
                self._queue.put_nowait(_Job("", tuple(speakers), 1, None))
            except queue.Full:
                log.error("Очередь голосовых оповещений переполнена — гудок пропущен")

    def _siren_over(self, camera_id: str) -> bool:
        """Пора ли оборвать сирену: досыпали, мельница встала, выключаемся или ждёт фраза другой мельницы."""
        with self._beeps_lock:
            if camera_id not in self._empty:
                return True
        with self._queue.mutex:
            return self._stopping.is_set() or any(job is None or job.text for job in self._queue.queue)

    def _siren_loop(self) -> None:
        while not self._stopping.wait(1):
            try:
                self.beep_due()
            except Exception:
                log.exception("Гудок")

    def say(self, text: str, speakers: Sequence[Speaker], times: int = 1) -> dict[str, str | None]:
        """Сказать сразу (кнопка «Проверить»): имя динамика → None при успехе или текст ошибки."""
        return self._play(_Job(text, tuple(speakers), times, None))

    def _run(self) -> None:
        while (job := self._queue.get()) is not None:
            try:
                self._play(job)
            except Exception:
                log.exception("Голосовое оповещение «%s» не удалось", job.text)

    def _play(self, job: _Job) -> dict[str, str | None]:
        results: dict[str, str | None] = {}
        stop = (lambda: self._siren_over(job.camera_id)) if job.siren_s else None
        if stop is not None and stop():
            return results  # досыпали, пока звучала фраза
        try:
            if job.siren_s:
                audio, audio_rate = siren(_SIREN_RATE, job.siren_s) * self._voice().volume, _SIREN_RATE
            elif not job.text:
                audio, audio_rate = loud(alarm(_RATE), 0.95 * self._voice().volume, drive=2.0), _RATE
            else:
                speech, rate = self._synthesizer().synthesize(job.text)
                audio, audio_rate = compose(speech, rate, self._voice(), job.times)
        except Exception as e:
            log.error("Синтез речи «%s» не удался: %s", job.text, e)
            for speaker in job.speakers:
                self._report(job, speaker, f"синтез речи: {e}", results)
            return results

        def play(speaker: Speaker) -> None:
            try:
                if stop is None:
                    speaker.play(audio, audio_rate)
                else:
                    speaker.play(audio, audio_rate, stop)
            except SpeakerError as e:
                self._report(job, speaker, str(e), results)
            except Exception as e:
                log.exception("Динамик %s", speaker.name)
                self._report(job, speaker, f"{type(e).__name__}: {e}", results)
            else:
                self._report(job, speaker, None, results)

        threads = [threading.Thread(target=play, args=(s,), daemon=True) for s in job.speakers]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    def _report(self, job: _Job, speaker: Speaker, error: str | None, results: dict[str, str | None]) -> None:
        results[speaker.name] = error
        if error:
            log.error("Динамик «%s»: %s", speaker.name, error)
        else:
            log.info("Динамик «%s»: %s", speaker.name, f"сказано «{job.text}»" if job.text else "сирена" if job.siren_s else "гудок")
        if self._on_result and job.event_id:
            self._on_result(job.event_id, f"динамик «{speaker.name}»", error is None, error)
