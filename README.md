# Stream Archive Manager

**Version 2.0.6** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

While playback feedback is visible, the seek capsule follows the media clock on each animation frame without restarting CSS position transitions, so the pill and playhead move as one rigid shape. The volume bubble's maximum entrance overshoot is now 105%.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
