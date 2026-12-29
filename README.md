# Stream Archive Manager

**Version 2.3.9** removes the background capsule from platform labels and removes the inner outline from disabled REC buttons. Storyboard is back on the original CPU-only FFmpeg path with one filter thread and one encoder thread; each generated storyboard index stores `processing_mode`, `generation_seconds`, and generation timestamps. The processing version is bumped so previous GPU-generated sheets are rebuilt on CPU.

**Version 2.3.7** further dims offline REC controls, moves each platform's channel count into a compact collapse capsule on the right, hides the divider handle until hover when chat is collapsed, and fine-tunes the timeline timers and centered Fullscreen control. Merge now probes source parts concurrently (the video remains stream-copied, so NVDEC does not apply). Storyboard uses NVDEC with CUDA downscaling where supported, multi-threaded CPU filtering/encoding, and automatic NVDEC/software fallbacks.

**Version 2.3.6** adds an opaque red gradient splitter with a 12 px width and double the previous height. Dragging is limited vertically to the visible handle; the chat can be collapsed by releasing within the shrinking preview panel and restored from the right edge. Preparing is green, offline REC controls are muted and disabled, and each platform group in Channels can be collapsed.

**Version 2.3.5** fixes the splitter indicator alignment: the pixel-snapped coordinate represents its center, so the 10 px bar is centered over the three grip dots again.

**Version 2.3.4** keeps the visible splitter at a fixed 10 CSS px width while dragging by snapping its horizontal center to the device-pixel grid. The handle no longer shimmers as it moves; its drag hit area, color, and grip dots are unchanged.

**Version 2.3.3** places the three 4 px circular grip dots in one vertically centered flex group with a 3 px gap. The center-to-center distance is therefore exactly 7 px for both pairs.

**Version 2.2.8** makes the splitter indicator fully opaque white and adjusts the right edge of the volume interaction zone to meet, without overlapping, the splitter hit area. The volume zone's left edge remains unchanged across desktop, intermediate, and narrow layouts.

**Version 2.2.7** adds an instant white resize indicator centered on the video/chat seam. Its height is twice the volume scale length (256 px, or 208 px on narrow screens), and its 8 px width is slightly greater than the volume rail thickness. The indicator moves with the seam and stays visible while resizing.

**Version 2.2.6** widens the invisible video/chat splitter hit area without moving the visible seam. Storyboard generation state survives periodic dashboard re-renders, keeping the button animated until all sheets are ready, then showing the ready checkmark.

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
