# Stream Archive Manager

**Version 2.1.0** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

The channel list uses fixed-width, clickable avatar capsules with a restrained slate-blue gradient. Each capsule is 50 px high with a 40 px avatar and equal 5 px top, bottom and left spacing. Hover changes only the gradient and shadow.

The seek capsule is positioned with a compositor transform in pixels, updated from the same per-frame media position as the played track. Its entrance animation lasts 170 ms; the timeline track is unchanged. All storyboard sheets are preloaded and retained in memory.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
