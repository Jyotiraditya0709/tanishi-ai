# desktop

### tanishi/desktop/__init__.py (2 lines)
Tanishi Desktop — System tray, notifications, always-on presence.

### tanishi/desktop/avatar.py (141 lines)
Tanishi Avatar Launcher — She has a face now.
- L33 class **AvatarHandler** Serve the avatar HTML with CORS and state endpoint.
  - L40 `do_GET()`; L70 `log_message(format, *args)`
- L74 `run_avatar_server(port, state_holder)` Run a tiny HTTP server for the avatar.
- L81 `launch_avatar_window(port)` Open the avatar in a small always-on-top window.
- L115 `main()` Launch the Tanishi avatar.

### tanishi/desktop/screen_watcher.py (372 lines)
Tanishi Screen Watcher — She sees everything.
- L33 class **ScreenContext** What Tanishi sees on screen right now.
- L45 class **WatcherConfig**
- L55 class **ScreenWatcher** Continuous screen monitor with intelligent change detection.
  - L87 `current_context()`; L133 `async analyze_screenshot(img_bytes, question)`; L233 `async watch_once()`; L290 `async run()`; L306 `pause()`; L310 `resume()`; L314 `stop()`; L317 `get_status()`
- L333 `create_vision_analyzer(claude_client, model)` Create the callback function that sends screenshots to Claude Vision.

### tanishi/desktop/tray.py (154 lines)
Tanishi System Tray — She lives in your taskbar.
- L23 `run_tray()` Run the system tray icon.
- L146 `main()`
