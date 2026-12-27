# Stream Archive Manager

**Version 1.10.4** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

The seek capsule is slightly smaller. Its width now follows a linear scale: 32 px at zero, then +4 px for every accumulated 5 seconds. The playhead anchor remains centered so the capsule moves as one rigid shape.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
