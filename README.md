# Stream Archive Manager

**Version 2.0.7** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

The seek capsule is positioned with a compositor transform in pixels, updated from the same per-frame media position as the played track. This avoids repeated left-position layout transitions during playback. The volume bubble's maximum entrance overshoot is now 105%.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
