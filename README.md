# Stream Archive Manager

**Version 2.2.5** gives the Channel or URL field the remaining width and keeps Add channel at a fixed compact width. For storyboardless VOD, the preview frame follows pointer events immediately while thumbnail decoding is delayed until the pointer rests; stale hover requests are invalidated and active hover seeks are no longer retargeted. Scrubbing remains separate.

**Version 2.1.3** changes the chat activity heatmap from bars to a smoothed YouTube-style curve with a translucent area fill, keeping the same one-second aggregation and passive canvas rendering.

**Version 2.1.2** adds a chat activity heatmap to the player timeline. Message density is grouped into one-second buckets and drawn on a passive canvas layer; live chat updates incrementally, and the map does not participate in seeking.

**Version 2.1.1** opens the dashboard in a normal Google Chrome tab and switches
playback to HTML5 Video. Chrome owns video decoding, A/V synchronization and presentation;
the old libmpv/OpenGL overlay is no longer used by the normal launcher.

The channel list uses fixed-width, clickable avatar capsules with a quiet graphite gradient. Each capsule is 50 px high with a 40 px avatar and equal 5 px top, bottom and left spacing.

During long keyboard seeks, the seek capsule follows the latest requested destination through a smoothed requestAnimationFrame controller, independent of delayed decoded frames. The red played rail and capsule use the same interpolated position, with no positional CSS transition.

On Windows 11 x64, install Python 3.10+ and Google Chrome, then start
`Start-Stream-Archive-Manager.bat`. The app uses the configured `chrome_path`
or `SAM_CHROME`, with the normal Chrome installation as fallback.
