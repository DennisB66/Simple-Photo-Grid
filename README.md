# Simple Photo Grid

A small self-hosted web server for uploading photos and publishing them as a public grid.

- **Public grid** at `/`: published photos only, click for a full-size lightbox (← → Esc). Click the photo to zoom in on that spot and move the mouse to look around; click again to zoom out. Right-click closes it (Shift + right-click for the browser's menu).
- **Share page** for each photo at `/p/<id>`, with preview metadata for link previews.
- **Manage page** at `/admin?album=<id>` (password protected): photos are managed one album at a time. Open an album to drag & drop uploads into it, edit titles and captions, publish or unpublish, move a photo to another album, or delete it.
- **Albums** at `/albums`, one page per album at `/a/<id>`. Every photo is in exactly one album. Create albums on the Manage page, rename the open album by typing the new name in the album name box and clicking *Rename Album* (next to *Create album*), and pick a cover with *Make cover*. An album only appears publicly once at least one of its photos is published. *Delete album* deletes the album together with its photos (after asking); an album synced with Meural has to be unsynced from Meural first.
- Photos are **stored under their own filename** (made safe for any file system). Uploading a file with the same name as a stored photo replaces that photo: it gets the new file and keeps its title, caption and publish state, and moves to the album you upload into. The name is compared without case and extension, so `IMG_1234.JPG` or `IMG_1234.png` also replaces `IMG_1234.jpg`. A photo synced to Meural gets its new file there at the next sync. Photos uploaded with earlier versions have generated names; *Settings → Storage & Sync* can rename them to their original filenames (a name another photo already has is left alone).
- New uploads are **drafts** unless you tick *Publish immediately*. Drafts and their image files return 404 to anyone who isn't logged in.
- **Settings → Appearance** in the admin menu: pick the site's theme, *Automatic* (follows each visitor's device), *Light* or *Dark*. It applies to the public pages too.
- **Settings → Meural Integration**: tick one or both modes. **Meural Cloud mode** syncs albums and views to playlists through the Meural cloud (with your Meural account, *Remove all photos from Canvas* and *Undo* on this page); **Meural Local mode** runs the slideshow and *Show on Canvas* straight over your network (with the Canvas's address under *Meural Local IP*, no account needed). With both ticked you get both; with neither, the Meural integration is off: the Views page and all Meural buttons are hidden, and your Meural login and settings are kept. The page shows the settings of the ticked modes. One *Save settings* button saves it all.
- **Settings → Storage & Sync** shows where photos and the database are stored, how much space they use, and moves photos to a new location after `PHOTO_GRID_PHOTOS` is changed.
- **Settings → Software update**: *Check for updates* looks for newer version tags (`vX.Y`) on GitHub, and *Install* puts the new version in place and restarts the site. A git checkout is fast-forwarded with git (refused if it has uncommitted changes); other copies (including Docker, and copies without git) download the files and back up the current code to `data/backups/` first. Your `docker-compose.yml` is kept; if the new version changes it, its copy is saved as `docker-compose.yml.new`. Under *All versions* you can also install any older version to go back; the database is backed up to `data/backups/` before every install (an older version doesn't know newer database changes), and a git checkout gets the older version as a detached checkout, leaving your branch as it is. Versions before v0.4.1 can't install updates themselves, so coming back from those means copying the files by hand. Restarting works with `start.ps1` and Docker.
- **Sync an album to Meural** from the Manage page (Cloud mode): with your Meural account connected, *Sync with Meural* next to *Save album* uploads the album to your Canvas frames as a playlist with the album's name. After changing the album, *Resync with Meural* updates the playlist (also its name). *Unsync from Meural* deletes the playlist from the Canvas, along with the photos no other view uses; the album and its photos stay. The playlist is kept as a view holding just that album, so it also shows under *Views*; after *Unsync from Meural* that view stays for the slideshow, and *Sync all views* skips it. A synced album can't be deleted until it's unsynced.
- **Views and Meural playlists**, on the admin **Views** page: a **view** is a name and the albums it holds (an album can be in several views). In Local mode the slideshow shows a view; in Cloud mode views are synced to Meural: connect your Meural (NETGEAR) account in *Settings → Meural Integration*, then click *Sync all views*: each view becomes a playlist on the Canvas with the photos of its albums, with the same titles and captions, sent to the frames you tick. Later syncs only upload what changed: new photos are added, and photos removed from its albums (or deleted), or albums taken out of the view, are taken off the playlist; photos no view uses any more are deleted from your Meural library. Only published photos are sent unless *Include drafts* is ticked. Photos are uploaded as upright JPEGs, at most 3840 px on the long side. Syncing is one-way and runs when you click *Sync all views*. Changes made in the Meural app to a published playlist are overwritten. *Delete view* deletes its playlist from Meural (and stops a slideshow of it); the albums and photos stay. Views can be made and edited in both modes; only syncing them needs Cloud mode and an account. Deleting an album just takes it out of its views. *Remove all photos from Canvas* (on the settings page) takes every playlist and photo off your frames, including content that didn't come from Simple Photo Grid. Nothing is deleted from your Meural library, and views stop being sent to the frames; *Undo* puts everything back. Albums that synced on their own in earlier versions become one-album views with the same playlist.

- **Publish an album to Google Photos**: once connected in *Settings → Google Photos*, *Sync with Google Photos* on the Manage page makes an album with the same name in your Google Photos, holding the album's published photos (original files, with title and caption as the description). *Resync with Google Photos* uploads new photos, updates titles, captions and the album's name, and takes out photos that were deleted, unpublished, moved to another album or replaced; a photo is uploaded only once, also when it moves to another album. *Sync all albums* on the settings page resyncs every album that syncs. Syncing is one-way and runs when you click. Google only lets apps manage what they added themselves, so: a photo taken out of its Google album stays in your Google Photos library, *Stop syncing to Google* (and deleting an album here) leaves its Google album as it is, and you share an album from the Google Photos app. If you delete the album in Google Photos, the next sync makes it again.
  **Set-up, once:** Google Photos is reached with your own (free) Google Cloud project. In the [Google Cloud console](https://console.cloud.google.com/): create a project, enable the **Photos Library API**, set up the OAuth consent screen (audience *External*), complete its *Branding* page (app name and e-mail, no logo; to publish, Google also wants a home page and privacy policy link on a domain of yours, listed under *Authorized domains*, e.g. a GitHub Pages site) and click **Publish app** under *Audience* (it stays grey until *Branding* is complete; without publishing, add your account under *Test users*, but then access ends after 7 days; an app only you use needs no review by Google, you'll just see an "unverified app" warning), then create an OAuth client of type **Desktop app**. Enter its Client ID and secret in *Settings → Google Photos* and click *Connect*. Google only sends the browser back to https sites or to the computer itself, not to a NAS address: when you're not using the site on the server itself, your browser ends up on a `http://127.0.0.1/…` page that doesn't load; copy that address into the box on the settings page to finish.

- **Canvas on your network** (Local mode): enter the Canvas's network address under *Meural Local IP* in *Settings → Meural Integration*, or click *Find with my Meural account* there (when an account is saved). Then *Show on Canvas* on a photo on the Manage page puts it on the frame immediately, and the slideshow on the **Views** page shows the photos of a view (a set of albums, made on the same page) one by one, every 30 seconds to 3 hours, optionally shuffled; a toggle starts and stops it. This goes straight to the frame over your local network, without the Meural cloud or an account. The frame doesn't keep these photos, and its own playlists keep playing in between, so remove those (*Remove all photos from Canvas*, with Cloud mode on) to show only the slideshow. Run the slideshow from one copy of Simple Photo Grid only: if a second copy (e.g. on the NAS, with a copied `data` folder) runs one on the same Canvas too, both send photos and each stays up shorter than set; stop it on the copy you don't use. The slideshow keeps running after a restart (in Local mode) and skips a frame that's asleep; switching Local mode off stops it. Simple Photo Grid has to be able to reach the frame, so a Docker install needs the NAS and Canvas on the same network.

## Run it

```powershell
.\start.ps1
```

Then open http://localhost:8000. On first visit to **Log in** you'll be asked to pick an admin password. For safety this can only be done from the machine itself (localhost).

Setup by hand: `python -m venv .venv`, then `.venv\Scripts\pip install -r requirements.txt`, then `.venv\Scripts\python app.py`.

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `PHOTO_GRID_HOST` | `127.0.0.1` | Use `0.0.0.0` to allow other devices on your network |
| `PHOTO_GRID_PORT` | `8000` | Port |
| `PHOTO_GRID_TITLE` | `Simple Photo Grid` | Site name shown in the header |
| `PHOTO_GRID_PASSWORD` | *(unset)* | Admin password, if set it overrides the one chosen at setup |
| `PHOTO_GRID_DATA` | `./data` | Where photos, thumbnails and the SQLite database are stored |
| `PHOTO_GRID_PHOTOS` | *(the data folder)* | Where photo files and thumbnails are stored, e.g. a NAS shared folder; the database stays in the data folder |
| `PHOTO_GRID_MAX_MB` | `100` | Max upload size per file |
| `PHOTO_GRID_BEHIND_PROXY` | `0` | Set to `1` behind an HTTPS reverse proxy, so links use the proxy's scheme and host name |
| `PHOTO_GRID_GITHUB_REPO` | `DennisB66/Simple-Photo-Grid` | Where updates come from |
| `PHOTO_GRID_MEURAL_API` | `https://api.meural.com/v1` | Meural API base URL (try `https://api.meural.com/v0` if syncing fails with HTTP 404) |
| `PHOTO_GRID_MEURAL_API_VERSION` | `4` | Value of the `x-meural-api-version` header |

## Data

Everything lives in `data/`: `originals/` (files as uploaded, under their own filename, in one folder per album named after it; renaming an album renames its folder. The album `<unsorted>` has no folder of its own: it holds the photos straight in `originals/`, its name can't be changed, and it's only shown while it holds photos), `thumbs/` (800px JPEG previews), `photos.db` (metadata, password hash), `secret.key` (session signing key). Back up this folder to back up the site.

You can also add or delete photos straight in the album folders (e.g. over the NAS share) and click *Resync with folders* on *Settings → Storage & Sync*: for every album (including `<unsorted>`), new image files in its folder are added and photos whose file is gone are removed, also when the album's whole folder was emptied or deleted. A photo whose file you moved to another album's folder (or straight into `originals/`, for `<unsorted>`) moves to that album and keeps its title, caption, publish state and Meural link; a copy, with the file still in its own folder too, is reported instead. A photo you put straight in `originals/` under the name of one that's already in an album's folder (case and extension ignored, as for uploads) is moved into that folder and replaces the photo there, like an upload with the same name: it keeps its title, caption, publish state and album, and when the file differs it gets a new thumbnail and its Meural copy is replaced at the next Meural sync. A folder in `originals/` with photos that no album uses yet becomes a new album with the folder's name. Albums left without photos are deleted (never `<unsorted>`; for an album synced with Meural, its playlist is deleted at the next Meural sync). Tick *Delete empty folders* to also delete their folders and any empty folder without an album; without it, no folder is deleted. An album whose folder still holds other files (e.g. ones that couldn't be added) is kept, so those aren't lost. When the photo storage holds no photos at all, for instance because the shared folder isn't mounted, nothing is changed. Hidden folders (starting with a dot) and system folders such as Synology's `@eaDir` and `#recycle` are skipped.

## Run it with Docker (e.g. on a Synology NAS)

`Dockerfile` and `docker-compose.yml` run the app in a container. Photos and the database stay in `./data` next to the compose file.

```sh
docker compose up -d --build
```

**Synology (DSM 7.2, Container Manager):**

1. In File Station, create `/docker/simple-photo-grid` and copy the project into it (without `.venv`). Copy your `data/` folder too, so your photos, admin password and Meural login come along. A running Canvas slideshow comes along too: stop it on the old copy, or both send photos to the Canvas.
2. Container Manager → **Project** → **Create**: path `/volume1/docker/simple-photo-grid`, *Use existing docker-compose.yml*.
3. Open `http://<NAS-IP>:8000`.

Without a copied `data/` folder, set `PHOTO_GRID_PASSWORD` in `docker-compose.yml` (the first-time setup page only works from the server itself, and in a container your browser never counts as that). For HTTPS, add a DSM reverse proxy (Control Panel → Login Portal → Advanced → Reverse Proxy) from `https://your.domain` to `http://localhost:8000` and set `PHOTO_GRID_BEHIND_PROXY: "1"`. To keep the photo files in a shared folder (say `/volume1/photo/simple-photo-grid`), uncomment the extra volume and `PHOTO_GRID_PHOTOS` in `docker-compose.yml`, rebuild, and move existing photos with *Settings → Storage & Sync*. Back up the `data` folder (and the photo folder, if separate) with Hyper Backup. To update, use *Software update* on the Settings page, or copy the new code over the old and rebuild the project. If a new version adds Python packages, rebuild the project once so they're part of the image.

## Putting it on the internet

The built-in server (Waitress) is production-grade, but put it behind HTTPS before exposing it, otherwise your admin password travels in plain text. Easy options are Caddy (`caddy reverse-proxy --from photos.example.com --to localhost:8000`, which gets certificates automatically), a Cloudflare Tunnel, or Tailscale Funnel.

## License

MIT, see [LICENSE](LICENSE).
