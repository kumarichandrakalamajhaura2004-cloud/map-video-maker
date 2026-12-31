# Map Video Maker (FREE Online CPU)

Phone ki RAM/CPU garam kiye bina **GitHub Actions ke FREE online Ubuntu CPU (4 vCPU, 16 GB RAM)** par HD map animation videos (jaise **Nepal**, **Malaysia**, ya multi-country route tours) banayein!

## Phone se Video kaise banayein (3 Simple Steps)

1. Is repo mein upar **`Actions`** tab par tap karein.
2. Left side se **`Render Map Video`** chunein aur **`Run workflow`** button dabayein.
3. Options bharein:
   - **`countries`**: Ek country (jaise `Nepal`) ya multiple countries comma se (jaise `Nepal, Malaysia`).
   - **`title` / `subtitle`**: Optional custom heading aur text.
   - **`duration`**: Video length in seconds (default `12`).
   - **`aspect_ratio`**: `9:16` (Reels/Shorts) ya `16:9` (YouTube).
   - **`fps`**: `30` (recommended), `24`, ya `60`.
   - **`highlight_color`**: Neon border glow ka color.
   - **`watermark`**: Optional channel name/handle.
4. Green **`Run workflow`** dabayein.
5. ~**1–3 minute** mein video ready ho jayegi → usi run ko kholein aur niche **`Artifacts`** se `.mp4` download kar lein!

## Optional Features

- **Background Music:** `assets/` folder mein apna `bg.mp3` (ya `bg.wav` / `bg.m4a`) upload kar dein — video ke saath auto-mix aur fade-out ho jayega.
- **Custom / Official Borders:** Natural Earth public domain borders (`50m`) default use hote hain (de-facto borders). Agar kisi country ke official/custom borders chahiye (jaise `india.geojson`), to us file ko `assets/` folder mein upload kar dein — script automatically wahi file use karegi!
- **Public Repo Benefit:** Public GitHub repo mein standard Linux runner (**4 vCPU, 16 GB RAM**) **unlimited FREE** milta hai. Apni koi private/secret cheez yahan upload na karein.
