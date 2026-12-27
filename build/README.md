# Build

Regenerates the site in this repository from a WhatsApp chat export.

## Pipeline

1. `render.py` turns the export (`export.zip` or the exported folder) into
   standalone chat pages, one per date range:

       python3 render.py export.zip -o site -o site/p01 --me "Me" --contact "Contact" \
           --from "YYYY-MM-DD" --to "YYYY-MM-DD" --no-cv --video-fit-mb 4.5

   Repeat for each range; each run writes `site/pNN/index.html` plus `site/pNN/media/`.

2. `split.py` cuts those pages into day-aligned fragments and writes
   `chunks/chunks/NNNN.html` plus `chunks/manifest.json`:

       python3 split.py site chunks

   It also strips delivery ticks, swaps the voice-note mic for the letter
   avatar, and rewrites media paths.

3. `assemble.py` builds the deployable tree in `dist/`:

       SRC=site CH=chunks/chunks OUT=dist python3 assemble.py

   It writes `dist/index.html` (the shell plus `page.js` inlined), the chunk
   fragments under `dist/c/`, copies media into `dist/pNN/media/`, and adds
   `robots.txt` and `.nojekyll`. `SRC` must be a directory containing the
   `pNN/media/` folders and the reference page used for the shell CSS.

## Page behaviour (`page.js`)

- Opens on the newest message; scrolling up pulls earlier fragments in above
  the viewport and keeps the scroll offset stable.
- Arrow buttons jump to the first and last fragment; the date picker jumps to
  any day by resetting the view to the fragment that holds it.
- Images reserve their exact box from width/height attributes and inline
  aspect-ratio, so nothing reflows when a file arrives. Decoding is queued two
  at a time, one batch per frame, within 350px of the viewport.
- Voice notes play one at a time, pause and resume in place, and the seek
  gesture only starts on a horizontal drag, never blocking vertical scroll.

## Notes

- No credentials, no personal data and no chat content live in this folder.
- The fragments and media in the repository are generated output; rerun the
  pipeline to change them.
