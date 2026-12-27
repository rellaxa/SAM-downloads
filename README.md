# Stream Archive Manager

**Version 1.10.2** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

The seek capsule and volume percentage bubble share one short entrance animation with a slight overshoot and settle. Repeated seek inputs update only the accumulated value without replaying or resizing the capsule.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
