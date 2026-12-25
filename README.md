# ZuriFlix MAX 6.0 — integrated entertainment platform

ZuriFlix MAX 6.0 builds on the MAX 5.0 Flask project. It adds a richer catalogue home page, separate movie and music shelves, trending and personalised recommendations, a unified in-site playback experience, and automatic next-title playback. It retains the existing account, profile, Kids mode, watchlist, continue-watching, creator, watch-party, TV, subscription, M-PESA, Stripe and Cloudflare Stream foundations.

This is a deployable application foundation, not a content-licensing package or a guarantee of Netflix-scale capacity. You must supply licensed media, production service credentials, monitoring and appropriately sized infrastructure.

## MAX 6.0 additions

- Home-page entertainment shelves: featured, picked for you, trending, movies/series, music and recently added.
- Horizontal responsive catalogue rails with poster artwork, creator, genre and direct in-app play links.
- Trending shelf based on recorded signed-in catalogue viewing events.
- Personalised recommendations based on a viewer's prior genres, with a catalogue fallback for new/anonymous viewers.
- Music and video catalogue sections, using the category field managed by administrators.
- Unified in-site HTML5 audio/video playback for authorised first-party stream URLs, plus the existing adaptive HLS playback for Cloudflare Stream.
- Official privacy-enhanced YouTube embeds remain available where the catalogue uses YouTube; YouTube's own player is required for those sources.
- Automatic next-title playback toggle (enabled by default), same-genre queue selection, and a next-title status indicator. Browser autoplay policies may require a viewer to press Play, especially for audio.
- More-like-this recommendations on the media detail page.
- Fixed media navigation continues to use generated `/media/<integer>` routes rather than undefined client-side URLs.
- Python runtime pinned to 3.12.10 for a stable Render deployment target.

## Important content and player notes

The in-site player is a native HTML5 audio/video player styled within ZuriFlix for first-party, rights-cleared stream URLs. Cloudflare Stream playback uses HLS through the existing delivery integration. YouTube-hosted sources must use YouTube's official embedded player; ZuriFlix does not scrape, proxy, download, or re-host YouTube content. Some providers restrict embedding, autoplay or regional playback.

A larger home page does not mean the app can invent or legally supply a film/music catalogue. Add titles through the Admin dashboard, using media you own or have a documented licence to stream. For first-party audio, configure a rights-confirmed HTTPS stream URL on the media asset. For video, configure a rights-confirmed stream URL or the existing Cloudflare Stream workflow. Add poster artwork and metadata to make each shelf attractive. The optional YouTube Data API search requires `YOUTUBE_API_KEY`; it is a discovery tool, not a content licence.

Automatic next playback is best-effort. Browsers and devices can block autoplay, and YouTube playback must remain inside its official embedded player. DRM, encrypted offline playback, automatic royalty payouts, native TV store applications, multi-CDN failover and large-scale AI model inference are not claimed as completed features in this release; these require separate providers, contracts, engineering and testing.

## Deploy to Render

1. Back up the existing production database before upgrading.
2. Extract this ZIP. Open the `zuri_next` folder.
3. Upload **the contents of `zuri_next`** to the root of your existing GitHub repository. Do not upload the folder as a nested directory.
4. Confirm `requirements.txt` contains only Python package requirements. Do not paste `render.yaml` into it.
5. Commit to the `main` branch.
6. In Render, keep Build Command `pip install -r requirements.txt` and Start Command `gunicorn app:app`.
7. Keep your existing Render environment variables. Do not paste secrets into GitHub or ChatGPT.
8. Deploy the latest commit and inspect the complete build and runtime logs.

The `.python-version` file requests Python 3.12.10. Existing tables are created by the application's existing startup flow; this release adds no required database columns for the home-page and player improvements. Always back up your database before deploying.

## Environment variables

Keep the existing values configured for `SECRET_KEY`, `DATABASE_URL`, `COOKIE_SECURE`, `YOUTUBE_API_KEY`, Cloudflare Stream, Stripe, M-PESA, email and rate-limit storage. Never commit actual credentials. A missing optional integration key disables that integration; it should not be replaced with a placeholder secret.

## Add movies and music

1. Sign in with an administrator account.
2. Open Admin and add a media entry.
3. Choose category `video` for movies/series or `music` for music.
4. Add title, creator/artist, genre, description, poster image URL and a valid YouTube video ID if using an official YouTube embed.
5. Confirm you have the rights to feature the content before publishing.
6. For first-party playback, add the authorised HTTPS stream asset and mark rights confirmed. For music, use an audio stream URL; for video, use a video/HLS stream URL.

The home page automatically groups published titles into its shelves. The more properly licensed catalogue entries and artwork you add, the richer those shelves become.

## Verification performed

- Python syntax compilation.
- Jinja template parsing for all HTML templates.
- Route/template endpoint consistency checks.
- ZIP integrity check.

A full Render deployment, live PostgreSQL migration, Cloudflare/Stripe/M-PESA transaction, browser autoplay test, DRM test, CDN failover test and production load test have not been performed in this environment. Validate those integrations in a staging service before relying on them in production.
