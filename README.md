# Stream Archive Manager

**Version 1.10.0** switches playback to HTML5 Video in an installed Google Chrome
App Mode window. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
