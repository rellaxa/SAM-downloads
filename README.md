# Stream Archive Manager

**Version 2.0.5** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

The seek capsule's center-position and width transitions now use the same 110 ms linear timing, keeping the pill rigid while it moves. The older volume feedback animation and gesture handling are restored: one burst per physical arrow-key press, with no bursts on key-repeat while held.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
