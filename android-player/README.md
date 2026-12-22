# Soulseek Player (Android)

Standalone Android client scaffold for Navidrome/Subsonic plus the recommendation API exposed by `soulseek-queue`.

## Build
- Android Studio Ladybug or newer
- JDK 17
- Android SDK 35
- Open `android-player/` as a Gradle project and run the `app` configuration, or run `./gradlew :app:assembleDebug`.

### Signing key for CI builds
An APK installs over the previous one only when both are signed with the same key. Create a key once and keep a backup:

```bash
keytool -genkeypair -keystore player.jks -alias player -keyalg RSA -keysize 2048 -validity 10000
```

Add these repository secrets (Settings → Secrets and variables → Actions): `ANDROID_KEYSTORE_BASE64` (output of `base64 -w0 player.jks`), `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`, `ANDROID_KEY_PASSWORD`. Without them CI signs each APK with a temporary key, so the old app must be uninstalled first.

## Configuration
In the app's Settings tab:
- Navidrome base URL (for example `https://music.example.com`), username and password.
- soulseek-queue base URL (for example `http://server:8090`).

The Navidrome client uses Subsonic token authentication (`md5(password + salt)`) and API v1.16.1 JSON responses. Recommendation integration uses the documented `/api/lastfm/recommendations` and `/api/playlists` routes from the repository README.

## Current implementation
- Navidrome connectivity check, Subsonic search3, random songs, starred tracks, stream URL generation.
- Recommendation requests for recent/top/loved tracks; create recommendation playlists and list playlists.
- Media3 playback service with MediaSession, seeking, and cover art.
- Screen state survives rotation; the password is hidden by default.
- Server URLs and credentials are configurable; no server addresses or credentials are hard-coded.

## Next engineering steps
Complete lyrics, queue persistence and controls, playlist detail/download handling, richer recommendation modes, and instrumented tests. This initial module is a working integration foundation, not yet a release-ready player.
