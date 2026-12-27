# Release notes

## Unreleased

### Updating automations

- For `recently_watched`, set a default Plex user or pass `user` or `user_id`. To intentionally retrieve all history accessible to your server token, pass `all_users: true` without a user selector. This option is available only through the action.
- History rows describe a viewing event. Use `viewed_at` and `event` for history, and request `media_details` for current watch state. Deleted items can lack a local key.
- Absolute addition and last-viewed filters interpret dates and times without offsets in Home Assistant’s timezone. Relative Plex intervals still work.
- Local rating keys must be positive decimal IDs. Continue using the string IDs returned by read actions.

### Queries and Assist

- A show or season change is confirmed only when Plex reports a positive episode count and every episode matches the requested state. Missing counts leave watch status unknown.
- Server owners can select their account as the history default. Omit unused user selectors. Blank names and ambiguous household switches are rejected.
- Restored key-based media details, related media, watch status, collection browsing and both watch-state writes. Related hubs retain their original pagination information.
- Reduced metadata requests for partial rows and episode progress. Sparse rating, runtime and technical filters now scan 100 library rows per page.
- Added optional `started_only` to TV catch-up and `include_new_episodes` to recent additions. Existing defaults are preserved.
- Added truncation indicators and available external IDs, release dates, personal ratings and episode counts. Corrected season, track and disc numbering.
- Assist now describes tool inputs and limits cast lists to five people. Request media details for the available cast. Discover and Watchlist retain the identifiers required by write tools.

### Connection and recovery

- Reconfigure an existing server through saved Plex discovery or manual URL and token entry. Both paths verify the machine identifier before saving.
- Refresh the section directory immediately with `list_libraries`. Other lookups refresh it after five minutes.
- Expired household sessions are discarded without automatically replaying writes. Options and diagnostics handle an unavailable server at startup.
