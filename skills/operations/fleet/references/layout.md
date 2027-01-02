# Window layout

Every time a window opens or closes, the fleet's iTerm windows are placed again in a grid that fills the usable
screen (`lib/fleet/layout.py`, hooked into `Windows.hold()` in `lib/fleet/launcher.py`).

- **When:** once, when the outermost `hold()` ends and it opened or closed at least one window. So `fleet up`,
  `fleet down --epic`, and each scaler round lay out once, however many windows they changed. A round that changed
  nothing moves nothing. Closing the last window does no layout.
- **Order:** the main group first, then each epic by name. In a group: control, dispatchers, workers, checkers, by
  number. The helper windows come last.
- **Screen:** the visible frame of the first screen (menu bar and Dock left out), read with AppKit from AppleScript.
  It needs no new permission. AppKit counts y from the bottom, iTerm from the top; `layout.to_top` converts.
- **Only ours:** only ids in this realm's `windows.json` are set, in one osascript call, with the numbers passed as
  arguments. No focus is taken and nothing is raised.
- **Display only:** any error, timeout (5 seconds), odd answer, or window closed by hand is ignored; the other
  windows are still placed.
- **Limits:** no window is smaller than 220 by 130 points. There is no overlap while a grid of cells that size
  holds all the windows (about 6 by 6 on a 1440 by 875 screen); with more, they overlap but stay on the
  screen. Only the first screen is used.
- **Not seen:** this was written without iTerm or a display. The AppleScript was compiled with `osacompile` but never
  run against a real screen; the layout and the hook are covered by tests with a fake `run`.
