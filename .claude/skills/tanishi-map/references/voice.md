# voice

### tanishi/voice/__init__.py (12 lines)
Tanishi Voice — Phase 3: She speaks, she listens.

### tanishi/voice/_deps.py (32 lines)
What voice mode needs that a plain install does not have, and the error that says how to get it.
- L13 class **VoiceDependencyError** A package voice mode needs is not installed. The message says which, and how to install it.
- L17 `install_hint(package)`
- L22 `require_numpy(feature)` Import numpy for `feature`, or raise VoiceDependencyError saying how to install it.

### tanishi/voice/listener.py (284 lines)
Tanishi Listener v3 — Perfect hearing with OpenAI Whisper.
- L27 class **TranscriptionResult**
- L35 class **TanishiListener** Microphone listener with OpenAI Whisper or Google STT.
  - L63 `async listen_once()`; L227 `check_wake_word(text)`; L275 `is_available()`; L278 `get_status()`

### tanishi/voice/pipeline.py (306 lines)
Tanishi Voice Pipeline v4 — FAST & Engaging.
- L68 class **PipelineConfig**
- L79 class **VoicePipeline** Fast, engaging voice conversation pipeline.
  - L119 `async process_once()`; L254 `async run_loop()`; L303 `stop()`

### tanishi/voice/realtime.py (356 lines)
Tanishi Voice Pipeline v5 — OpenAI Realtime API.
- L48 class **RealtimeConfig**
- L57 class **RealtimeVoicePipeline** OpenAI Realtime API voice pipeline.
  - L76 `async connect()`; L305 `async run()`; L343 `stop()`
- L351 `async start_realtime_voice(voice)` Start the Realtime voice pipeline. Called from CLI.

### tanishi/voice/speaker.py (439 lines)
Tanishi Speaker v3 — Sounds like a real person.
- L25 class **VoiceConfig**
- L56 class **TanishiSpeaker** Text-to-speech that sounds like a real human conversation.
  - L136 `async precache_fillers()`; L178 `async speak_cached_filler()`; L191 `stop()`; L200 `async speak(text)`; L372 `async speak_filler()`; L377 `set_voice(voice_name)`; L394 `is_available()`; L398 `is_speaking()`; L401 `get_status()`; L409 `list_voices()`
- L413 `speak(text, config)` Convenience TTS wrapper with explicit offline behavior.

### tanishi/voice/voice_config.py (9 lines)
Voice pipeline params. Mutated by autoresearch.
