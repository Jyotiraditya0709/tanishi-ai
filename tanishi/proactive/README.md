# Proactive mode

<!-- f11:aside vision -->
This package aims to run in the background, speak up when something needs attention (low battery, high CPU or RAM use, a break, an event in the next few minutes), listen for a wake word, and give a briefing each morning.
<!-- /f11:aside -->

## What is not checked

<!-- f11:aside limits -->
No entry in build/FEATURES.json checks this package, so none of its behaviour is checked.
The calendar is a local JSON file, `proactive_events.json` at the project root; there is no Google Calendar connection.
The wake word listener does not start without a Picovoice access key; the sentinel and the briefing do not need one.
The briefing is not limited to your machine: it fetches weather and news headlines from public web services.
<!-- /f11:aside -->

## Files

<!-- f11:aside reference -->
| File | Role |
| --- | --- |
| `run_proactive.py` | entry point that runs the sentinel, the briefing and the wake word listener together |
| `sentinel.py` | background loop that watches battery, CPU, RAM, breaks and calendar events |
| `daily_briefing.py` | morning briefing: weather, news, calendar, system state and autoresearch results |
| `wake_word.py` | Picovoice Porcupine listener, default keyword `jarvis` |
| `proactive_speak.py` | shared helper for unprompted speech |
| `calendar_helper.py` | local JSON event store |
<!-- /f11:aside -->

## Set it up

<!-- f11:aside howto -->
Install the extra packages:

```bash
pip install psutil pvporcupine pyaudio requests pandas SpeechRecognition pyttsx3
```

For the wake word, sign up at https://console.picovoice.ai/, copy your access key and add it to `.env`:

```
PICOVOICE_ACCESS_KEY=ac_your_key_here
```

To use a custom wake word, train it in the Picovoice console, download the `.ppn` file and point to it in `.env`:

```
TANISHI_KEYWORD_PATH=/path/to/your_keyword.ppn
```

Try each part on its own first:

```bash
python -m tanishi.proactive.daily_briefing
python -m tanishi.proactive.sentinel
python -m tanishi.proactive.wake_word
```

Run everything together (the briefing fires at 07:00 by default):

```bash
python -m tanishi.proactive.run_proactive
python -m tanishi.proactive.run_proactive --no-wake
python -m tanishi.proactive.run_proactive --briefing-now
python -m tanishi.proactive.run_proactive --hour 8 --minute 30
```

Add events in `proactive_events.json` at the project root:

```json
[
  {"id": "1", "title": "Standup", "start": "2026-04-08T09:00:00"},
  {"id": "2", "title": "Design review", "start": "2026-04-08T15:00:00"}
]
```

Tune the thresholds with the constants at the top of `sentinel.py`, and the reminder cooldowns with its `COOLDOWN` dict:

```python
BATTERY_CRITICAL_PCT = 15
BATTERY_LOW_PCT = 25
CPU_HIGH_PCT = 90
RAM_HIGH_PCT = 90
BREAK_INTERVAL_MIN = 90
```
<!-- /f11:aside -->
