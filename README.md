# Stream Archive Manager

**Version 1.10.5** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

The seek capsule width follows the rendered label, with a fixed 10 px inset on each side. Values with the same digit count keep the same width; adding another digit makes the capsule wider. The zero state remains a 32 px circle, and the centered playhead anchor and one-time entrance animation are unchanged.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
