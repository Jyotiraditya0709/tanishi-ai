# proactive

### tanishi/proactive/__init__.py (14 lines)
Tanishi proactive mode — always-on JARVIS-class daemon.

### tanishi/proactive/calendar_helper.py (71 lines)
Calendar helper — supports a simple local JSON file so the briefing and sentinel
- L33 `get_today_events()` Return today's events sorted by start time.
- L53 `get_upcoming_events(within_minutes)` Return events whose start is within the next N minutes.

### tanishi/proactive/daily_briefing.py (266 lines)
Morning Daily Briefing — the alfred_ / JARVIS "Good morning, sir" moment.
- L34 `get_weather()` Open-Meteo — no API key required.
- L73 `get_hn_top(limit)` Top Hacker News — no API key.
- L94 `get_india_news(limit)` Google News RSS for India — no API key.
- L118 `get_system()`
- L133 `get_calendar_today()`
- L142 `get_autoresearch_wins()` Read autoresearch_results/results.tsv and summarize last 24h of self-improvement.
- L175 `assemble_briefing_context()` Gather everything into a structured text block for the brain prompt.
- L241 `speak_briefing()` The main 'Good morning, sir' moment.

### tanishi/proactive/proactive_speak.py (292 lines)
Proactive speak helper — v4, pygame-free.
- L252 `speak_raw(text)` Speak text directly, no brain formatting.
- L268 `speak_through_brain(prompt, mood, extra_context)` Full pipeline: brain phrases the prompt, then OpenAI TTS speaks it.

### tanishi/proactive/run_proactive.py (128 lines)
Tanishi Proactive Daemon — the always-on JARVIS orchestrator.
- L27 `briefing_scheduler(hour, minute)` Fires speak_briefing() once per day at the configured time.
- L50 `main()`

### tanishi/proactive/sentinel.py (183 lines)
Proactive Sentinel — the thing that makes Tanishi feel alive.
- L159 `run_sentinel()` Main sentinel loop. Blocks forever. Designed to run in a background thread.

### tanishi/proactive/wake_word.py (163 lines)
Wake word listener using Picovoice Porcupine + PvRecorder.
- L92 `run_wake_word(callback, keyword)` Block forever on wake word detection. Runs callback each time the word is heard.
