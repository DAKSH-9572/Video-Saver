# Video Saver

Live site: https://video-saver-jade.vercel.app

Save YouTube and Instagram videos in the quality they were uploaded in.
Only save videos you made, or have permission to keep.

| Where | How it downloads | YouTube | Size limit |
|---|---|---|---|
| **Windows PC** | On your computer | Yes | None |
| **Android app** | On your phone | Yes | None |
| **Website / iPhone** | On the web server | Usually refused by YouTube | 220 MB, 5 minutes |

YouTube refuses many requests that come from web servers ("Sign in to confirm you're not a bot").
That is decided by YouTube and can't be fixed in this code. The PC and Android apps use your own
internet connection, so use those for YouTube.

## Run it on your PC

Open PowerShell and run these one by one:

```
winget install ffmpeg
winget install DenoLand.Deno
pip install -U -r requirements.txt
```

Close PowerShell, open a new one, then double-click `start.bat` and open http://127.0.0.1:5000.
Files go to `Downloads\VideoSaver` (change it in Settings). If downloads break, open
**Settings → System check** and click **Update yt-dlp**.

## Android

Download `VideoSaver.apk` from [Releases](https://github.com/DAKSH-9572/Video-Saver/releases/latest), open it, and allow
installs from your browser when Android asks. Then use **Share → Video Saver** in YouTube or Instagram,
or paste a link. Files are saved to `Downloads/VideoSaver`.

## iPhone

Open the website in Safari, tap **Share → Add to Home Screen**. It opens full screen like an app.

There is also a native app in `ios/`. Apple only lets signed apps run on an iPhone, so the
`VideoSaver-unsigned.ipa` in Releases must be signed with your own Apple ID before it will install.

## Hosting

The project deploys to Vercel as it is. On Vercel (or with `VS_HOSTED=1`) it runs in hosted mode: no
cookies, no stored files, and settings that touch the server are switched off.

`.github/workflows/apps.yml` builds both apps when their code changes and publishes a release.
