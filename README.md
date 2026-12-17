# Podcast Player

# Podcast Player

Search for podcasts, play their episodes on the eisy itself, and keep your place in each one.

## What it does

- **Find shows**: search the Podcast Index's open podcast directory (set `SEARCH_TEXT`, press *Search Podcasts*), or paste a feed address in `FEED_URL` and press *Load Pasted Feed Address*.
- **Play**: *Play Latest Episode*, *Pick Episode* (plays it), *Play / Pause*, *Pause*, *Play / Resume*, *Stop*, *Next (Newer) Episode*, *Previous (Older) Episode*, *Skip Forward* / *Skip Back* (30 seconds by default), *Restart Episode*.
- **Sound**: Bluetooth speaker or the back earphone jack (*Auto* prefers Bluetooth), plus a volume setting. Playback uses ffmpeg, which is already on the eisy.
- **Favorites**: up to 10 shows. *Save to Favorites*, *Remove from Favorites*, *Move Favorite Up/Down*, *Play Favorite* (plays that show's latest episode).
- **Episodes**: the newest 25 of the selected show are listed in *Pick Episode*. The plugin assumes the feed lists newest first, which is the usual order.
- **Remembers your place** for each episode, so playing it again continues from there (about 2 seconds earlier). Pause and Skip work by restarting playback at the new position, so there is a short gap each time. Skipping forward past the end simply ends the episode. The length shown comes from the feed, which is sometimes wrong; once an episode has played to its end, the measured length is used instead.
- **New-episode alerts** for favorite shows only. A message appears on the plugin's configuration page, the *New Episodes* line counts them (an eisy program can watch it), and `UD_MOBILE_ALERTS=yes` also sends them to UD Mobile. `ALERTS=no` turns it all off.

## Notes

- Podcast search uses the Podcast Index's keyless search address (`api.podcastindex.org/search`). No account or key is needed. Artwork and previews are not used. Only the show name, publisher, feed address and episode count are kept.
- The search service ignores the number of results asked for, so the plugin trims the list to `MAX_RESULTS` itself.
- Podcast audio is fetched straight from each show's own host; some hosts occasionally answer with an error, so playback retries a few times before showing an error.
- Settings are described on the plugin's configuration page.

## License Notice

This plugin's development referenced the following source(s), whose license is not on the standard permissive allowlist. Review their license terms before relying on or redistributing this plugin:

- [itunes search](https://github.com/mdewilde/itunes-search) -- license: unknown
- [GitHub - rpodcast/podindexr: Access the podcastindex API from R · GitHub](https://github.com/rpodcast/podindexr) -- license: NOASSERTION
- [GitHub - mj-kiwi/podcast-index-api · GitHub](https://github.com/mj-kiwi/podcast-index-api) -- license: unknown

See LICENSE.md for full third-party attribution.
