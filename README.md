# Stream Archive Manager

**Version 2.0.4** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

The seek capsule uses a real width/height transition on a center-anchored element with a constant fully rounded radius. No clip-path is used. It settles at the same 12×12 px circular size as the playhead dot, while intermediate frames remain rounded.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
