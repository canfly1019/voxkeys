#!/usr/bin/env python3
"""
Voxkeys — Core engine + CLI entry point
Hold hotkey to record → Whisper transcription → LLM polish → paste to cursor

Pipeline architecture:
- Press the configured hotkey → capture target window id, then start Recorder.
- Release the hotkey → Job is enqueued; user can immediately press it again to record the
  next segment while the worker is still transcribing/polishing the previous one.
- A single worker thread drains the queue (FIFO) so paste-back order matches the
  order segments were spoken.
- Paste re-activates the captured window and restores the previous clipboard after.
"""

import os
import sys
import time
import wave
import queue
import tempfile
import subprocess
import threading
import shutil
import argparse
import itertools
import math
from array import array
from dataclasses import dataclass, field
from typing import Optional, Callable, List

from config import load_config

keyboard = None
_keyboard_import_error = None

# ─── Dependency Check ────────────────────────────────────────────────────────

def check_dependencies():
    """Check for required system tools. Returns list of missing ones."""
    missing = []
    for cmd in ("xclip", "xdotool", "xprop"):
        if shutil.which(cmd) is None:
            missing.append(cmd)
    return missing


def get_keyboard():
    """Import pynput's keyboard backend only when hotkeys are actually needed."""
    global keyboard, _keyboard_import_error
    if keyboard is not None:
        return keyboard
    try:
        from pynput import keyboard as kb
    except Exception as e:
        _keyboard_import_error = e
        raise RuntimeError(
            "Unable to initialize global hotkeys. Make sure an X11 display is "
            "available and DISPLAY is set. Wayland sessions may need X11/XWayland."
        ) from e
    keyboard = kb
    _keyboard_import_error = None
    return keyboard


HOTKEY_NAMES = {
    "ctrl_r": "Right Ctrl",
    "alt_r": "Right Alt",
    "f8": "F8",
    "f9": "F9",
    "f10": "F10",
    "f12": "F12",
}


def _keyboard_key_for_name(name):
    kb = get_keyboard()
    normalized = str(name or "f9").strip().lower()
    if normalized not in HOTKEY_NAMES:
        normalized = "f9"
    return getattr(kb.Key, normalized), HOTKEY_NAMES[normalized]


def configure_default_hotkeys():
    if CONFIG.get("hotkey") is None:
        key, display = _keyboard_key_for_name(CONFIG.get("record_hotkey", "f9"))
        CONFIG["hotkey"] = key
        CONFIG["hotkey_display"] = display

# ─── Config ──────────────────────────────────────────────────────────────────

CONFIG = load_config()
CONFIG.update({
    "output_mode": "clipboard",
    "hotkey": None,
    "hotkey_display": "F9",
    "sample_rate": 16000,
    "channels": 1,
})

# Optional OpenCC for zh-CN → zh-TW normalization. Soft dep; falls back to identity.
try:
    from opencc import OpenCC
    # s2tw, not s2twp: plain glyph conversion only. The "p" variant also
    # swaps in Taiwan vocabulary, which turns 智能合約 into 智慧合約 — wrong
    # for web3 writing, where the Taiwanese term is 智能合約 too.
    _opencc_s2tw = OpenCC("s2tw")
    def _normalize_zh_tw(text: str) -> str:
        return _opencc_s2tw.convert(text)
except Exception:
    def _normalize_zh_tw(text: str) -> str:
        return text

# ─── Per-app detection ───────────────────────────────────────────────────────

# wm_class / window-title substrings → app category. First match wins.
APP_PATTERNS = [
    ("terminal", ["gnome-terminal", "xfce4-terminal", "konsole", "xterm",
                  "alacritty", "kitty", "terminator", "tilix", "lxterminal",
                  "mate-terminal", "agent-deck", "agent_deck"]),
    ("telegram", ["telegram-desktop", "telegram"]),
    ("slack",    ["slack"]),
    ("discord",  ["discord"]),
    ("email",    ["gmail", "outlook", "thunderbird", "mail —", "mail -"]),
    ("code",     ["code", "vscode", "intellij", "pycharm", "neovim", "sublime"]),
    ("social",   ["twitter", "x.com", "facebook", "instagram", "threads"]),
    ("docs",     ["notion", "obsidian", "google docs", "logseq"]),
]

# Tone overlay appended to the cleanup/translate prompt when per_app_prompts=on.
APP_TONE = {
    "terminal": "Context: writing in a terminal. Keep terse and command-like; "
                "preserve paths, flags, and identifiers exactly.",
    "telegram": "Context: chatting on Telegram. Casual, friendly tone. "
                "Short sentences are fine. Lowercase is fine.",
    "slack":    "Context: writing on Slack. Casual professional tone. Concise.",
    "discord":  "Context: chatting on Discord. Casual, playful. Short.",
    "email":    "Context: composing an email. Formal-polite tone. Proper greeting / sign-off.",
    "code":     "Context: writing inside a code editor — treat the text as a comment or doc. Technical, precise.",
    "social":   "Context: a social-media post. Punchy, engaging, short.",
    "docs":     "Context: a long-form note (Notion/Obsidian/docs). Clear, well-structured prose.",
}


def detect_app_category() -> str:
    """Return an app category for the current X11 active window, or 'general'."""
    return _active_window_category_and_text()[0]


def _active_window_category_and_text():
    """Return (category, wm_class/title text) for the active X11 window."""
    try:
        wid = subprocess.run(
            ["xdotool", "getactivewindow"], capture_output=True, text=True, timeout=1
        ).stdout.strip()
        if not wid:
            return "general", ""
        wm_class = subprocess.run(
            ["xprop", "-id", wid, "WM_CLASS"], capture_output=True, text=True, timeout=1
        ).stdout.lower()
        title = subprocess.run(
            ["xdotool", "getwindowname", wid], capture_output=True, text=True, timeout=1
        ).stdout.lower()
        haystack = wm_class + "\n" + title
        for cat, patterns in APP_PATTERNS:
            if any(p in haystack for p in patterns):
                return cat, haystack
    except Exception:
        pass
    return "general", ""

LANGUAGE_RULES = {
    "zh": "Output in Traditional Chinese (Taiwan usage). "
          "If the input mixes Chinese and English, keep the English parts as-is. "
          "Remove Chinese filler words (嗯、啊、那個、就是、然後...).",
    "zh-cn": "Output in Simplified Chinese (Mainland China usage). "
             "If the input mixes Chinese and English, keep the English parts as-is. "
             "Remove Chinese filler words (嗯、啊、那个、就是、然后...).",
    "en": "Output in English. "
          "Remove filler words (um, uh, like, you know, so, then...).",
    "ja": "Output in Japanese (日本語). "
          "If the input mixes Japanese and English, keep the English parts as-is. "
          "Remove filler words (えーと、あの、まあ、なんか...).",
}

LANGUAGE_RULES_DEFAULT = (
    "Output in the same language as the input. "
    "If the input mixes multiple languages, preserve each language as-is. "
    "Remove filler words appropriate to the detected language."
)


LANGUAGE_NAMES = {
    "zh": "Traditional Chinese (Taiwan)",
    "zh-cn": "Simplified Chinese (Mainland)",
    "en": "English",
    "ja": "Japanese",
}


def build_system_prompt(input_lang=None, output_lang=None, app=None):
    """Build a system prompt. Two base modes:
    - Same language (or no output_lang): conservative cleanup only.
    - Different language: translate.

    If `app` is provided and matches a known category, a context tone hint
    is appended.
    """
    output_lang = (output_lang or "").strip() or None
    tone = APP_TONE.get(app or "", "")
    suffix = f"\n\n{tone}" if tone else ""

    if not output_lang or output_lang == input_lang:
        lang_rule = LANGUAGE_RULES.get(input_lang, LANGUAGE_RULES_DEFAULT)
        return f"""You are a strict speech-to-text cleanup assistant.
The user's speech has already been transcribed by a speech recognition system. Your ONLY job is:
1. {lang_rule}
2. Fix obvious typos / recognition errors (e.g. homophones the recognizer clearly misheard).
3. Add proper punctuation and sentence breaks.
4. DO NOT paraphrase, rewrite, summarize, reorder, or change any words beyond fixing recognition errors. Preserve every word the user actually said.
5. DO NOT answer the content. If the input is a question, just clean the question text.
6. DO NOT add content, explanations, or quotation marks.
7. Output the cleaned text directly, nothing else.
Keep technical terms and code-related content unchanged.{suffix}"""

    target = LANGUAGE_NAMES.get(output_lang, output_lang)
    source = LANGUAGE_NAMES.get(input_lang, "the source language")
    return f"""You are a translator.
The user's speech has been transcribed from {source}. Translate it to {target}.

Rules:
1. Output ONLY the translation, no explanations, no quotes, no source text.
2. Preserve meaning faithfully. Do not paraphrase loosely.
3. Use natural {target}; remove filler words appropriate to the source language.
4. Keep technical terms, code, names, and numbers unchanged.
5. If the input is a question, translate it as a question — do not answer.{suffix}"""


def build_edit_prompt(input_lang=None, output_lang=None, source_text="", app=None):
    """Edit-by-voice: user speaks an instruction; LLM edits the selected text.
    The user message will be the spoken instruction; the system prompt carries
    the source text and the rules.
    """
    target = LANGUAGE_NAMES.get(output_lang or input_lang, "the same language as the source")
    instr_lang = LANGUAGE_NAMES.get(input_lang, "the source language")
    tone = APP_TONE.get(app or "", "")
    suffix = f"\n\n{tone}" if tone else ""
    return f"""You are a precise text editor.
The user has selected the text below and given you a voice instruction (transcribed from {instr_lang}).
Apply the instruction to the text. Output ONLY the edited text, in {target}.

Original text:
\"\"\"
{source_text}
\"\"\"

Rules:
1. Output only the edited text, no explanations, no quotes, no preamble.
2. Preserve line breaks and structure unless the instruction asks otherwise.
3. Apply the instruction literally; do not add unrequested changes.
4. Keep code, paths, identifiers, and numbers unchanged unless explicitly asked.{suffix}"""

# ─── Job & Events ────────────────────────────────────────────────────────────

# Phases:
#   recording      — audio capture in progress
#   queued         — released, waiting for worker
#   loading_model  — first job triggers Whisper model load
#   transcribing   — Whisper running
#   transcribed    — raw text ready (transient)
#   polishing      — LLM polish in progress
#   done           — text pasted; row is clickable to recopy
#   empty          — recording was empty / no speech detected
#   polish_failed  — LLM call failed; raw text was pasted instead
#   error          — unrecoverable error in pipeline


@dataclass
class Job:
    id: int
    frames: List[bytes] = field(default_factory=list)
    language: Optional[str] = None
    output_language: Optional[str] = None
    provider: str = "github"
    raw_text: str = ""
    polished_text: str = ""
    phase: str = "recording"
    error: str = ""
    # Per-app context (e.g. "telegram", "code"); used to tune the polish prompt.
    app: str = "general"
    # Edit-by-voice: when set, the spoken text is treated as an instruction
    # applied to this captured selection (Ctrl+C right before recording).
    edit_source: Optional[str] = None
    # X11 window id focused when the user pressed the record hotkey. Paste
    # re-activates this window so text lands where they were speaking, even if
    # focus moved during transcribe/polish.
    target_window: Optional[str] = None


_job_counter = itertools.count(1)
_event_callback: Optional[Callable] = None
_status_callback: Optional[Callable] = None


def set_event_callback(fn):
    """Register a structured-event callback. fn receives a dict per phase change."""
    global _event_callback
    _event_callback = fn


def set_status_callback(fn):
    """Legacy single-line callback. Prefer set_event_callback for richer events."""
    global _status_callback
    _status_callback = fn


def _emit(job: Optional[Job], phase: str, **extra):
    """Update a job's phase and notify subscribers."""
    if job is not None:
        job.phase = phase

    if _event_callback:
        payload = {"job_id": job.id if job else None, "phase": phase}
        if job is not None:
            payload.update({
                "raw_text": job.raw_text,
                "polished_text": job.polished_text,
                "error": job.error,
            })
        payload.update(extra)
        try:
            _event_callback(payload)
        except Exception:
            pass

    if _status_callback:
        legacy = _legacy_status_for(job, phase, extra)
        if legacy is not None:
            try:
                _status_callback(legacy)
            except Exception:
                pass

    if not _event_callback and not _status_callback:
        # CLI fallback — emit a compact line so users can see pipeline progress.
        prefix = f"[#{job.id}] " if job else ""
        if phase == "transcribed":
            print(f"{prefix}transcribed: {job.raw_text}")
        elif phase == "done":
            print(f"{prefix}done: {job.polished_text}")
        elif phase == "error":
            print(f"{prefix}error: {job.error}")
        else:
            print(f"{prefix}{phase}")


def _legacy_status_for(job, phase, extra):
    """Map a structured event to the legacy status_callback strings."""
    if phase == "recording":
        return "recording"
    if phase == "queued":
        return "recording_done"
    if phase == "loading_model":
        return "loading_model"
    if phase == "transcribing":
        return "transcribing"
    if phase == "transcribed" and job:
        return f"transcribed:{job.raw_text}"
    if phase == "polishing":
        return "polishing"
    if phase == "done" and job:
        return f"output:{job.polished_text}"
    if phase == "empty":
        return "no_speech"
    if phase == "polish_failed" and job:
        return f"polish_failed:{job.error}"
    if phase == "error" and job:
        return f"error:{job.error}"
    return None


# ─── Recorder ────────────────────────────────────────────────────────────────


class Recorder:
    """One Recorder per hotkey press. Captures into its own job.frames buffer."""

    def __init__(self, job: Job):
        self.job = job
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _run(self):
        try:
            import pyaudio
        except Exception as e:
            self.job.error = f"{type(e).__name__}: {e}"
            _emit(self.job, "error")
            return

        p = pyaudio.PyAudio()
        stream = None
        try:
            stream = p.open(
                format=pyaudio.paInt16,
                channels=CONFIG["channels"],
                rate=CONFIG["sample_rate"],
                input=True,
                frames_per_buffer=1024,
            )
        except Exception as e:
            self.job.error = f"{type(e).__name__}: {e}"
            _emit(self.job, "error")
            p.terminate()
            return

        try:
            while not self._stop.is_set():
                try:
                    data = stream.read(1024, exception_on_overflow=False)
                except Exception:
                    break
                self.job.frames.append(data)
        finally:
            try:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
            except Exception:
                pass
            p.terminate()


def save_audio_to_wav(frames):
    """Save recorded frames to a temporary WAV file."""
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    with wave.open(tmp.name, "wb") as wf:
        wf.setnchannels(CONFIG["channels"])
        wf.setsampwidth(2)  # 16-bit
        wf.setframerate(CONFIG["sample_rate"])
        wf.writeframes(b"".join(frames))
    return tmp.name


# ─── Transcription ───────────────────────────────────────────────────────────

# Known Whisper hallucination phrases (Chinese subtitle watermarks, etc.)
HALLUCINATION_PATTERNS = [
    "字幕by索兰娅",
    "字幕by索蘭婭",
    "索兰娅",
    "索蘭婭",
    "字幕提供",
    "字幕制作",
    "字幕製作",
    "请不吝点赞",
    "請不吝點贊",
    "订阅我的频道",
    "訂閱我的頻道",
    "感谢观看",
    "感謝觀看",
    "谢谢观看",
    "謝謝觀看",
    "欢迎订阅",
    "歡迎訂閱",
    "thank you for watching",
    "thanks for watching",
    "please subscribe",
    "like and subscribe",
]

NO_SPEECH_PROB_THRESHOLD = 0.6
# A deliberately conservative preflight check. It only rejects near-digital
# silence; real microphone room noise normally sits well above this level.
MIN_AUDIO_RMS = 30.0

GPUSTACK_STT_MODELS = (
    "breeze-asr-25",
)


def _is_hallucination(text):
    normalized = text.strip().lower().replace(" ", "")
    for pattern in HALLUCINATION_PATTERNS:
        if pattern.replace(" ", "").lower() in normalized:
            return True
    return False


def _audio_rms(frames: List[bytes]) -> float:
    """Return RMS amplitude for native 16-bit mono PCM frames."""
    samples = array("h")
    samples.frombytes(b"".join(frames))
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return 0.0
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


# Single shared model instance — loaded lazily, used only by the worker thread
# (faster-whisper's WhisperModel is not safe under concurrent transcribe calls).
whisper_model = None
_whisper_model_lock = threading.Lock()


def _load_whisper_model(job: Optional[Job] = None):
    global whisper_model
    if whisper_model is not None:
        return
    with _whisper_model_lock:
        if whisper_model is not None:
            return
        if job is not None:
            _emit(job, "loading_model")
        from faster_whisper import WhisperModel
        whisper_model = WhisperModel(
            CONFIG["whisper_model"],
            device="cpu",
            compute_type="int8",
        )


def preload_whisper_model():
    """Warm local Whisper in the background so the first dictation is faster."""
    if CONFIG.get("stt_provider") == "groq" and CONFIG.get("groq_api_key"):
        return
    if (CONFIG.get("stt_provider") == "gpustack"
            and CONFIG.get("gpustack_api_key")
            and CONFIG.get("gpustack_base_url")):
        return
    if whisper_model is not None:
        return

    def run():
        try:
            _load_whisper_model()
        except Exception:
            # First real transcription will surface the error through the job row.
            pass

    threading.Thread(target=run, daemon=True).start()


def _transcribe_job(job: Job, wav_path: str) -> str:
    global whisper_model

    _emit(job, "transcribing")
    whisper_lang = job.language
    if whisper_lang == "zh-cn":
        whisper_lang = "zh"

    # Cloud STT paths. Both use OpenAI-compatible audio transcriptions and fall
    # back to local Whisper on errors so a network blip never strands dictation.
    stt_provider = CONFIG.get("stt_provider")
    if stt_provider == "groq" and CONFIG.get("groq_api_key"):
        try:
            return _transcribe_with_groq(wav_path, whisper_lang, CONFIG["groq_api_key"])
        except Exception:
            # Soft fall-through to local Whisper.
            pass
    elif (stt_provider == "gpustack"
          and CONFIG.get("gpustack_api_key")
          and CONFIG.get("gpustack_base_url")):
        try:
            return _transcribe_with_openai_compatible(
                wav_path,
                whisper_lang,
                CONFIG["gpustack_api_key"],
                CONFIG["gpustack_base_url"],
                CONFIG.get("gpustack_stt_model", GPUSTACK_STT_MODELS[0]),
            )
        except Exception:
            # Soft fall-through to local Whisper.
            pass

    _load_whisper_model(job)

    segments, _info = whisper_model.transcribe(
        wav_path,
        language=whisper_lang,
        beam_size=5,
        vad_filter=True,
        condition_on_previous_text=False,
    )

    filtered = []
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        if seg.no_speech_prob > NO_SPEECH_PROB_THRESHOLD:
            continue
        if _is_hallucination(text):
            continue
        filtered.append(text)

    return " ".join(filtered)


def _transcribe_with_groq(wav_path: str, language: Optional[str], api_key: str) -> str:
    """Groq OpenAI-compatible audio.transcriptions endpoint (whisper-large-v3).
    Faster + more accurate than local small/medium, free tier is generous.
    """
    return _transcribe_with_openai_compatible(
        wav_path,
        language,
        api_key,
        "https://api.groq.com/openai/v1",
        "whisper-large-v3",
    )


def _transcribe_with_openai_compatible(
    wav_path: str,
    language: Optional[str],
    api_key: str,
    base_url: str,
    model: str,
) -> str:
    """Transcribe a WAV through an OpenAI-compatible audio endpoint."""
    import requests

    if not base_url or not api_key or not model:
        raise ValueError("STT endpoint, API key, and model are required")

    data = {"model": model, "response_format": "json"}
    if language:
        data["language"] = language
    with open(wav_path, "rb") as f:
        r = requests.post(
            f"{base_url.rstrip('/')}/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": (os.path.basename(wav_path), f, "audio/wav")},
            data=data,
            timeout=120,
        )
    r.raise_for_status()
    text = (r.json().get("text") or "").strip()
    if _is_hallucination(text):
        return ""
    return text


# ─── LLM Polish ──────────────────────────────────────────────────────────────

# A single worker drains the queue in order, so one request that never returns
# wedges every later dictation at "queued". Both SDKs default to 600s with
# retries, which is effectively forever for a dictation tool: fail fast instead
# and let _polish_job fall back to pasting the raw transcript.
# Worst case wait is POLISH_TIMEOUT * (POLISH_RETRIES + 1) = 90s. Polish is
# usually 1-4s, but the shared GPUStack server queues requests when other
# clients load it: measured 17-35s replies and many >40s, so a 30s cap pasted
# the raw transcript far too often. The retry also covers transient 5xx.
POLISH_TIMEOUT = 45.0
POLISH_RETRIES = 1


def polish_with_claude(text, prompt):
    import anthropic
    client = anthropic.Anthropic(api_key=CONFIG["anthropic_api_key"],
                                 timeout=POLISH_TIMEOUT,
                                 max_retries=POLISH_RETRIES)
    message = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1024,
        system=prompt,
        messages=[{"role": "user", "content": text}],
    )
    return message.content[0].text.strip()


def polish_with_gpustack(text, prompt):
    import openai

    base_url = CONFIG["polish_base_url"].rstrip("/")
    model = CONFIG["gpustack_polish_model"]
    if not base_url or not model:
        raise ValueError("Polish endpoint and model are required")
    client = openai.OpenAI(
        api_key="magpie",  # the local magpie gateway needs no key; the client requires a value
        base_url=base_url,
        timeout=POLISH_TIMEOUT,
        max_retries=POLISH_RETRIES,
    )
    response = client.chat.completions.create(
        model=model,
        max_tokens=1024,
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": text},
        ],
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    return response.choices[0].message.content.strip()


def polish_with_openai(text, prompt):
    import openai
    client = openai.OpenAI(api_key=CONFIG["openai_api_key"],
                           timeout=POLISH_TIMEOUT,
                           max_retries=POLISH_RETRIES)
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": text},
        ],
    )
    return response.choices[0].message.content.strip()


def _strip_wrapping_fences(text: str) -> str:
    """Remove model-added wrappers around the entire response."""
    cleaned = text.strip()

    if cleaned.startswith("```") and cleaned.endswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2:
            return "\n".join(lines[1:-1]).strip()

    for quote in ('"""', "'''"):
        if cleaned.startswith(quote) and cleaned.endswith(quote):
            return cleaned[len(quote):-len(quote)].strip()

    return cleaned


def _polish_job(job: Job, text: str) -> str:
    if not text.strip() or job.provider == "none":
        return text
    _emit(job, "polishing")
    app = job.app if CONFIG.get("per_app_prompts") else None
    if job.edit_source is not None:
        prompt = build_edit_prompt(job.language, job.output_language,
                                   source_text=job.edit_source, app=app)
    else:
        prompt = build_system_prompt(job.language, job.output_language, app=app)
    try:
        if job.provider == "claude":
            return _strip_wrapping_fences(polish_with_claude(text, prompt))
        if job.provider == "openai":
            return _strip_wrapping_fences(polish_with_openai(text, prompt))
        if job.provider == "gpustack":
            return _strip_wrapping_fences(polish_with_gpustack(text, prompt))
    except Exception as e:
        job.error = f"{type(e).__name__}: {e}"
        _emit(job, "polish_failed")
    return text


# ─── Output to Cursor ────────────────────────────────────────────────────────

# Matches terminal detection in APP_PATTERNS / legacy output_text paths.
TERMINAL_NAMES = (
    "gnome-terminal", "xfce4-terminal", "konsole",
    "xterm", "alacritty", "kitty", "terminator",
    "tilix", "lxterminal", "mate-terminal",
    "agent-deck", "agent_deck",
)

# How long to wait after paste before restoring the previous clipboard.
# Too short → some apps still read the restored (old) content; too long →
# the user briefly can't copy/paste their own stuff.
_CLIPBOARD_RESTORE_DELAY = 0.20
_CLIPBOARD_SETTLE_TIMEOUT = 0.50


def _get_active_window_id() -> str:
    """Return the X11 window id of the focused window, or ""."""
    try:
        return subprocess.run(
            ["xdotool", "getactivewindow"],
            capture_output=True, text=True, timeout=1,
        ).stdout.strip()
    except Exception:
        return ""


def _window_alive(wid: str) -> bool:
    if not wid:
        return False
    try:
        r = subprocess.run(
            ["xdotool", "getwindowname", wid],
            capture_output=True, text=True, timeout=1,
        )
        return r.returncode == 0
    except Exception:
        return False


def _activate_window(wid: str) -> bool:
    """Focus `wid`. Returns True if activation was attempted successfully."""
    if not wid or not _window_alive(wid):
        return False
    try:
        subprocess.run(
            ["xdotool", "windowactivate", "--sync", wid],
            capture_output=True, timeout=2,
        )
        return True
    except Exception:
        return False


def _is_terminal_window(wid: str) -> bool:
    if not wid:
        return False
    try:
        wm_class = subprocess.run(
            ["xprop", "-id", wid, "WM_CLASS"],
            capture_output=True, text=True, timeout=1,
        ).stdout.lower()
        window_title = subprocess.run(
            ["xdotool", "getwindowname", wid],
            capture_output=True, text=True, timeout=1,
        ).stdout.lower()
        return (
            any(t in wm_class for t in TERMINAL_NAMES)
            or any(t in window_title for t in TERMINAL_NAMES)
        )
    except Exception:
        return False


def _read_clipboard() -> str:
    """Read CLIPBOARD selection; empty string on any failure."""
    try:
        result = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            capture_output=True, text=True, timeout=2,
        )
        return result.stdout or ""
    except Exception:
        return ""


def _write_clipboard(text: str) -> bool:
    """Set CLIPBOARD to `text`. Returns True if xclip accepted the write."""
    try:
        process = subprocess.Popen(
            ["xclip", "-selection", "clipboard"],
            stdin=subprocess.PIPE,
        )
        process.communicate(text.encode("utf-8"), timeout=5)
        return process.returncode in (0, None)
    except Exception:
        return False


def _wait_clipboard_equals(text: str, timeout: float = _CLIPBOARD_SETTLE_TIMEOUT) -> bool:
    """Poll until CLIPBOARD matches `text`, or timeout. Mitigates paste races."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _read_clipboard() == text:
            return True
        time.sleep(0.03)
    return False


def output_text(text, *, target_window: Optional[str] = None, submit: bool = False):
    """Paste text into the window the user was in when they started recording.

    - Re-activates `target_window` before pasting so focus drift during
      transcribe/polish doesn't dump text into the wrong app.
    - Snapshots CLIPBOARD before overwrite and restores it after paste so the
      user's previous copy buffer is not permanently clobbered.
    - Falls back to the currently focused window if the target is gone.
    - With `submit`, presses Enter after pasting, but only when the user is
      still in the original window: if they moved on, the text is left for
      them to review.
    """
    if not text:
        return

    still_there = bool(target_window) and _get_active_window_id() == target_window
    wid = target_window if _window_alive(target_window or "") else ""
    if not wid:
        wid = _get_active_window_id()
    press_enter = submit and still_there

    if CONFIG["output_mode"] != "clipboard":
        if wid:
            _activate_window(wid)
            time.sleep(0.05)
        ctrl = get_keyboard().Controller()
        ctrl.type(text)
        if press_enter:
            _press_enter()
        return

    previous = _read_clipboard()
    _write_clipboard(text)
    _wait_clipboard_equals(text)

    if wid:
        _activate_window(wid)
        # Brief settle so the target actually receives the key event.
        time.sleep(0.05)

    if _is_terminal_window(wid):
        subprocess.run(
            ["xdotool", "key", "--clearmodifiers", "ctrl+shift+v"],
            capture_output=True, timeout=2,
        )
    else:
        subprocess.run(
            ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
            capture_output=True, timeout=2,
        )
    if press_enter:
        _press_enter()

    # Give the app time to read CLIPBOARD before we put the old value back.
    # Skip restore when there is nothing to restore or it already matches.
    if previous != text:
        time.sleep(_CLIPBOARD_RESTORE_DELAY)
        _write_clipboard(previous)


def _press_enter():
    # Let the app finish handling the paste first, or Enter can land before
    # the text does.
    time.sleep(0.15)
    subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"],
                   capture_output=True, timeout=2)


# ─── Worker Thread ───────────────────────────────────────────────────────────

_job_queue: "queue.Queue[Job]" = queue.Queue()
_worker_started = False
_worker_lock = threading.Lock()


def _ensure_worker():
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        t = threading.Thread(target=_worker_loop, daemon=True)
        t.start()
        _worker_started = True


def _worker_loop():
    while True:
        job = _job_queue.get()
        try:
            _process_job(job)
        except Exception as e:
            job.error = f"{type(e).__name__}: {e}"
            _emit(job, "error")
        finally:
            _job_queue.task_done()


def _process_job(job: Job):
    if not job.frames:
        _emit(job, "empty")
        return
    if _audio_rms(job.frames) < MIN_AUDIO_RMS:
        _emit(job, "empty")
        return
    wav_path = save_audio_to_wav(job.frames)
    try:
        text = _transcribe_job(job, wav_path)

        # Whisper only knows the generic "zh" and emits Simplified for it, so
        # picking 中文（繁體）in the UI changes nothing at the STT layer. The
        # conversion has to happen here. This used to be gated on
        # provider == "none", leaving the LLM prompt as the only zh-TW
        # enforcement — and that instruction loses to the surrounding "do not
        # rewrite any words" rules, so Simplified leaked through on every
        # provider. Normalize before polish instead, so the model already sees
        # Traditional and has nothing to convert.
        target_lang = job.output_language or job.language
        zh_tw_target = target_lang == "zh" and job.language in ("zh", "zh-cn")
        if zh_tw_target:
            text = _normalize_zh_tw(text)

        job.raw_text = text
        if not text.strip():
            _emit(job, "empty")
            return
        _emit(job, "transcribed")
        polished = _polish_job(job, text)
        # Safety net: the model can still reintroduce Simplified when it
        # rewrites a phrase. OpenCC is idempotent on Traditional input.
        if zh_tw_target:
            polished = _normalize_zh_tw(polished)
        job.polished_text = polished
        # Edit mode replaces a selection; never submit that on the user's behalf.
        output_text(polished, target_window=job.target_window,
                    submit=bool(CONFIG.get("auto_submit")) and job.edit_source is None)
        # If polish raised, _polish_job already emitted "polish_failed" — keep
        # that phase so the GUI shows the row as a fallback (raw text pasted),
        # not a clean success.
        if job.phase != "polish_failed":
            _emit(job, "done")
    finally:
        try:
            os.unlink(wav_path)
        except Exception:
            pass


# ─── Hotkey Logic ────────────────────────────────────────────────────────────

_active_recorder: Optional[Recorder] = None
_recorder_lock = threading.Lock()
SELECTION_UNSAFE_APPS = {"terminal", "code"}


def _grab_selection(app_cat: str) -> str:
    """Capture the user's *actual* text selection for edit-by-voice.

    Returns "" when nothing is selected so the job falls through to plain
    dictation.

    Important: after a normal dictate, CLIPBOARD still holds the previous
    paste. Blindly reading clipboard after Ctrl+C would treat that leftover
    as a selection, put the job into edit mode, and often paste the previous
    message back (LLM keeps the "source" when the spoken text is not an
    edit instruction). Only treat clipboard as a selection if Ctrl+C
    *changed* it.
    """
    if app_cat in SELECTION_UNSAFE_APPS:
        return ""
    try:
        before = _read_clipboard()
        subprocess.run(
            ["xdotool", "key", "--clearmodifiers", "ctrl+c"], timeout=1
        )
        time.sleep(0.18)
        after = _read_clipboard()
        # Real selection → clipboard content changes. Leftover paste from the
        # previous dictation does not, so we correctly fall through to plain
        # dictate.
        if after.strip() and after != before:
            return after.strip()
        return ""
    except Exception:
        return ""


def _is_record_hotkey(key):
    """Return True when the given keyboard event is the record hotkey."""
    try:
        configure_default_hotkeys()
    except RuntimeError:
        return False
    return key == CONFIG["hotkey"]


def on_press(key):
    """Hotkey down → record. If text is selected, use speech as an edit instruction."""
    global _active_recorder
    if not _is_record_hotkey(key):
        return
    with _recorder_lock:
        if _active_recorder is not None:
            return

        # Capture focus *before* selection grab / recording so paste lands in
        # the window the user was actually speaking into.
        target_window = _get_active_window_id() or None

        app_cat, _window_text = _active_window_category_and_text()
        tone_app_cat = app_cat if CONFIG.get("per_app_prompts") else "general"

        # Selection capture sends Ctrl+C. Never do that in terminals/Codex/code
        # because it can interrupt the active session.
        edit_source = _grab_selection(app_cat) or None

        job = Job(
            id=next(_job_counter),
            language=CONFIG.get("language"),
            output_language=CONFIG.get("output_language") or None,
            provider=CONFIG.get("provider", CONFIG.get("llm_provider", "github")),
            app=tone_app_cat,
            edit_source=edit_source,
            target_window=target_window,
        )
        _active_recorder = Recorder(job)
        _ensure_worker()
        _emit(job, "recording", edit_mode=bool(edit_source))
        _active_recorder.start()


def on_release(key):
    """Hotkey up — close out this segment's recorder and enqueue the job."""
    global _active_recorder
    if not _is_record_hotkey(key):
        return
    with _recorder_lock:
        recorder = _active_recorder
        _active_recorder = None
    if recorder is None:
        return
    recorder.stop()
    job = recorder.job
    if not job.frames:
        _emit(job, "empty")
        return
    _emit(job, "queued")
    _job_queue.put(job)


# ─── CLI Entry Point ─────────────────────────────────────────────────────────

def main():
    cfg = load_config()

    parser = argparse.ArgumentParser(description="Voxkeys — Linux voice dictation tool")
    parser.add_argument("--model", default=cfg["whisper_model"],
                        choices=["tiny", "base", "small", "medium", "large-v3"],
                        help="Whisper model size")
    parser.add_argument("--lang", default=cfg["language"],
                        help="Language code (zh/en/ja...), leave empty for auto-detect")
    parser.add_argument("--provider", default=cfg["provider"],
                        choices=["claude", "openai", "gpustack", "none"],
                        help="LLM provider")
    parser.add_argument("--output", default="clipboard",
                        choices=["clipboard", "type"],
                        help="Output mode")
    parser.add_argument("--hotkey", default=cfg.get("record_hotkey", "f9"),
                        choices=list(HOTKEY_NAMES.keys()),
                        help="Hold-to-record hotkey")
    args = parser.parse_args()

    CONFIG["whisper_model"] = args.model
    CONFIG["language"] = args.lang if args.lang != "auto" else None
    CONFIG["provider"] = args.provider
    CONFIG["output_mode"] = args.output
    CONFIG["record_hotkey"] = args.hotkey
    CONFIG["hotkey"] = None
    try:
        configure_default_hotkeys()
    except RuntimeError as e:
        print(str(e))
        if _keyboard_import_error:
            print(f"Details: {_keyboard_import_error}")
        sys.exit(1)

    missing = check_dependencies()
    if missing:
        print(f"Missing system tools: {', '.join(missing)}")
        print(f"Install with: sudo apt install {' '.join(missing)}")
        sys.exit(1)

    if CONFIG["provider"] == "claude" and not CONFIG["anthropic_api_key"]:
        print("Please set ANTHROPIC_API_KEY (env var or ~/.config/voxkeys/config.json)")
        sys.exit(1)
    if CONFIG["provider"] == "openai" and not CONFIG["openai_api_key"]:
        print("Please set OPENAI_API_KEY (env var or ~/.config/voxkeys/config.json)")
        sys.exit(1)
    if CONFIG["provider"] == "gpustack" and (
        not CONFIG["polish_base_url"] or not CONFIG["gpustack_polish_model"]
    ):
        print("Please configure the polish endpoint (polish_base_url) and model")
        sys.exit(1)

    hotkey_name = CONFIG.get("hotkey_display") or str(CONFIG["hotkey"]).replace("Key.", "").upper()
    lang_display = CONFIG["language"] or "auto-detect"
    print(f"""
╔══════════════════════════════════════╗
║  Voxkeys — Voice Dictation          ║
║  Hold {hotkey_name:<6} to speak, release to output ║
║  Ctrl+C to quit                      ║
╚══════════════════════════════════════╝
  Model:    {CONFIG['whisper_model']}
  Language: {lang_display}
  LLM:      {CONFIG['provider']}
  Output:   {CONFIG['output_mode']}
""")

    with get_keyboard().Listener(on_press=on_press, on_release=on_release) as listener:
        listener.join()


if __name__ == "__main__":
    main()
