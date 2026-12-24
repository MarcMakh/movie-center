# Movie Center

A movie and TV library for Windows, with a built-in player. Point it at your video folders and it sorts them into
movies and shows, then fills in posters, ratings and plots. It runs entirely on your own computer.

- Understands single films, franchise folders and season folders, and tracks each episode
- Plays videos in the app, with a queue, playlists and resume
- Posters, ratings and episode guides from TVmaze, IMDb and Wikipedia, with no account or key needed

No videos or artwork are included.

## Run it
You need Windows and Python 3.13. FFmpeg is optional, and is used to read and play more video formats.

```powershell
py -3.13 -m pip install pywebview
py -3.13 app.py
```

Without `pywebview` it opens in your browser instead.

To make a standalone `Movie Center.exe`, install PyInstaller too and run `build.bat`. `Start Movie Center.bat` then opens it.

## Files
| File | What it does |
|---|---|
| `app.py` | Local server, library scan, movie and show details, player |
| `index.html` | The whole interface |
| `build.bat` | Builds the `.exe` |

Your library, covers and downloaded data are saved next to the app and are ignored by Git. The server only listens on
`127.0.0.1:8132`, so other computers can't reach it.

Not affiliated with IMDb, TVmaze or Wikipedia. Names and artwork belong to their owners.
