# Files System: Implementation, Caveats & Contracts

How uploaded files, tool-created files, and their memory frames work — and the
sharp edges discovered while building it. Read this before touching file
handling code.

## Four paths, one memory shape

A file enters memory four ways, and they must produce the **same** data state:

1. **Upload** — `/files/upload`, or a chat attachment (`upload_file_to_memory`).
2. **Agent-authored** — the `write_file` tool.
3. **Downloaded** — the `download_file` tool fetches a document from a URL
   (allowlisted types, SSRF and robots checks, size cap, sandbox quota) and calls
   the same memory step.
4. **Indexed** — the file-index pass (`pipeline/file_index.py`) reconciles files
   already on the sandbox disk (host-dropped or mounted) into file frames with
   `source_type="file_index"`.

All four funnel through `apply_file_to_memory` (`pipeline/files.py`), which owns
the frame, the `file_*` slots, the `entity_*` slots, and CSV row frames. Before
this shared step existed upload and the tool diverged: upload extracted entities
and row frames, the tool wrote neither, so identical bytes produced two different
memories (measured in `assistant/experiments/file_write_parity/`). **Do not add a
separate file writer that builds its own frame** — call `apply_file_to_memory`.
A download is all-or-nothing: if the memory step fails, the written file is
removed and the tool reports the failure, so a success means the file is on disk
*and* in memory.

## Supported formats

**Uploadable + writable (15):** `txt`, `md`, `html`, `csv`, `json`, `geojson`,
`ics`, `pdf`, `docx`, `odt`, `xlsx`, `xls`, `ods`, `pptx`, `odp`. The single
source of truth is `SUPPORTED_UPLOAD_EXTS` (`pipeline/files.py`), mirrored by the
frontend (`frontend/src/utils/uploadFormats.ts`) and pinned by a test that parses
the backend file.

**Upload-only images (4):** `png`, `jpg`, `jpeg`, `webp` (`IMAGE_UPLOAD_EXTS`,
mirrored by the frontend). They are accepted by `/files/upload` for qwen4
vision, not by `write_file`; `extract_file_content` stores no text/entities for
them and `file_profile` records only `{kind: "image", format, bytes}`. Chat
attachments pass the current disk bytes transiently to the local model's
`images` field (at most four images per turn); no image bytes enter memory or
episodes. See `docs/VISION.md`.

**Dropped from upload, still readable:** `rtf`, `eml`, `tsv`, `xml`. These
are no longer *accepted* for new uploads, but their extractors stay in
`extract_file_content` because files already on disk must remain readable.
Removing the extractors would orphan existing files. The upload list and the read
set are deliberately different.

**Never supported:** `.doc`, `.ppt` (no offline pure-Python reader).

## Writing (agent-authored files)

`write_file` renders the agent's text into **real bytes** for the file's
extension via `render_file_bytes` (`pipeline/files.py`), then writes with
`write_sandbox_bytes` (atomic, traversal-checked). The writer table is
`FILE_WRITERS`; every `SUPPORTED_UPLOAD_EXTS` entry has one.

- Text-ish (`txt`, `md`, `csv`) are the content verbatim; `json` is wrapped so it
  is valid JSON if the agent passed prose.
- `html` writes a **complete document**: a content fragment is wrapped in
  `<!DOCTYPE html>` with a charset and a title taken from its first `<h1>`, while
  a document the agent wrote in full (`<!DOCTYPE html>` or `<html>`) is kept
  verbatim. An untagged message is escaped into a `<p>` so prose containing `<`
  cannot become a stray tag. A bare fragment is technically renderable but has no
  charset (accented text mojibakes when opened from disk) and no title.
- `ics` builds real VEVENTs, from one of two shapes. A complete iCalendar document
  (`BEGIN:VCALENDAR…`) is parsed and re-serialized by the `icalendar` library and
  written as-is — the model writes ICS directly, and it carries fields no
  hand-rolled convention can (description, status, timezone). Otherwise plain prose
  becomes a single event titled with its first line and dated today, because
  prose-as-literal-bytes extracts to `''`. The library formats both shapes; nothing
  hand-builds ICS text.
- Binary formats use their encoder library (`python-docx`, `openpyxl`, `xlwt`,
  `odfpy`, `python-pptx`, `reportlab`).

**Refusal rule.** `write_file` refuses an extension with no writer
(`ToolResult(success=False, error="cannot write .x: no writer …")`). It must
never write the string with a document extension: that produced files Word calls
corrupt (a `.docx` containing `b'name,rol'`), which is the defect the parity
experiment exists to prevent. **Do not add a fallback that writes text under a
binary extension.**

## Editing (agent changes to an existing file)

`edit_file` is a precise text replace: read the file, replace a region, write it
back. There are **two ways to say where**, so an edit can be as exact as the read
that found it:

- **Line range** — `start_line`/`end_line`, 1-based and inclusive, exactly the
  numbers `read_file` shows (`[lines 201-250 of 628]`). Replaces that range; an
  empty `new_text` deletes it. This is the paging handle applied to editing, and
  it is what makes editing a file larger than the window precise: the model names
  the lines it just read instead of reproducing them.
- **Anchor** — `old_text`/`new_text` replace a matched region. It is
  **whitespace-tolerant** (exact match first, then any run of whitespace matches
  any other) but never fuzzy beyond that.

**Prefer the line range.** The anchor mode asks the model to reproduce text
exactly; whitespace tolerance covers small drift, but an ambiguous or slightly
different anchor costs a turn to retry — which is why editing a file through chat
was observed to take several turns. The line range is the cheaper path (`read_file`
already shows the numbers), and the tool description steers the model to it. The
turns that prompted this are no longer in the container log (the backend was
rebuilt and `docker logs` had rotated), so the reason is recorded here rather than
cited from a log line.

**Ambiguity is refused, not guessed.** An `old_text` that matches more than one
region is refused unless `replace_all=true` is explicit, and the error names the
line number of every match so the model can add context or switch to a line range.
`replace_all` defaults to **false** — a short anchor silently rewriting the whole
file is the failure this prevents.

**`old_text` is also the line-mode anchor.** Given both a range and `old_text`, the
tool verifies the lines at that range still match before replacing — a
compare-and-swap, so a stale line number cannot edit the wrong lines. The result
names the range that was replaced and the file's new line total, so the model knows
where it landed and that later line numbers shifted.

**Text only.** A binary document (`.docx`, `.pdf`, `.xlsx`, `.pptx`,
`.odt`/`.ods`/`.odp`, `.rtf`) is refused with a redirect. `read_file` *extracts*
a document to text, but the bytes on disk are not that text (a `.docx` is a zip),
so an exact match can never be found. Editing a document means **read → rewrite
with `write_file`**, which re-renders real bytes and re-runs extraction so memory
stays in step. This asymmetry — read extracts, edit replaces bytes — is why the
refusal exists; without it the model gets a misleading "old_text not found" and
dead-ends.

**A failed match is recoverable.** The error names the file size and the closest
region, so the model can correct its `old_text` rather than hitting a wall. Do
not replace this with a bare "not found".

**An edit refreshes memory.** After writing, `edit_file` runs
`apply_file_to_memory` — the same step `write_file` and `append_file` use — so the
file's `file_profile` and CSV row frames stay true to the bytes. It writes no
content slot: memory holds what the file *is*, not what it contains.

**The Files page saves directly.** `PUT /files/{frame_id}/content {content}` writes
the bytes and runs the same `apply_file_to_memory`, so editing in the browser and
editing through the tool leave identical memory. Text only: a binary document is
refused with 415 (a textarea cannot round-trip its bytes), and the viewer offers
no Edit button for one.

## Building and querying without reading

`append_file(path, content)` and `search_file(path, query)` are the format-agnostic
pair for working with a file **without holding it in context**. They replaced a
CSV-specific `add_rows`, which assumed a format the sandbox does not.

- **`append_file`** adds text to a file, creating it if absent. The model adds a
  line without reading the existing content, so a large file never has to enter
  the window to grow. Generic: a CSV row, a JSONL record, a log line and a
  markdown section all append the same way. If the file exists and does not end
  with a newline, one is inserted first so appended lines do not merge into the
  last line. Text formats only — a binary document is refused with the same
  read → rewrite redirect as `edit_file`. Memory is refreshed through
  `apply_file_to_memory`, the one step upload and `write_file` share.
- **`search_file`** returns the lines that match a query, with line numbers —
  membership ("is this email already in the list?") and targeted lookup. A
  case-insensitive substring by default; `regex=true` for a pattern. It resolves
  a path the same way `read_file` does (both share `_read_by_path_strategies`),
  so an uploaded file is reachable by disk name or frame name. Results are capped
  (`MAX_SEARCH_MATCHES`), and a capped result says so.

**Dedup is composition.** Search first, append only what is missing. No format
assumption, and no new format-specific tool to maintain. If an airtight
guarantee is ever wanted it belongs as a generic option (`unique_lines=True`),
never as CSV awareness.

## Mailbox dumps (a tree of `.eml` files)

A mailbox dump is thousands of `.eml` messages in a tree. Drop it into the
host-visible sandbox folder (`~/Documents/Agent/Development` in dev) — nobody
uploads a thousand files, and `.eml` is deliberately not in the upload allowlist.

- **Read one:** `read_file("mail/2026-03/msg-001.eml")` extracts the
  `From`/`To`/`Cc`/`Subject`/`Date` headers and the plain-text body
  (`extract_text_from_eml`) — never the MIME boundaries.
- **Find across the tree:** `search_file(glob="mail/**/*.eml",
  query="invoice")` searches **every** matching file in one call and names the
  file for each match. Each file is read through `_read_file_text`, so an `.eml` is
  searched as its *extracted* text — the same text `read_file` returns.
- **Bounded:** `max_matches` (≤ `MAX_SEARCH_MATCHES` 80), at most
  `MAX_SEARCH_FILES` 200 files scanned, and files over `MAX_SEARCH_FILE_BYTES`
  5 MB are skipped — each with a note. A narrow glob touches none of them.
- **No frames needed.** A file that arrives on disk has no memory frame:
  `list_files` lists it with `frame_id: null`, `glob` finds it, and
  `search_file` / `read_file` reach it by path. Nothing has to be uploaded or
  indexed first.

## Renaming

`rename_file(path, new_name)` — the agent tool — and `PATCH /files/{frame_id}
{new_name}` — the Files-page route — share **one implementation**
(`files.rename_file`). It moves the disk file and its path-qualified file frame
together, so the old name stops resolving and the new one works immediately. It
keeps the extension fixed — renaming a `.txt` to `.docx` would leave text bytes
under a document name — and refuses to overwrite an existing file rather than
silently clobber it. A bare `new_name` keeps the file in its folder; include a
slash to move it. It is a first-class operation on purpose: the model should not
have to compose read+write+delete, which can lose the file if it fails midway.

**Frames are path-qualified and looked up by path.** `file_safe_name` is the
sandbox-relative path and `file_name` is always the basename the user sees
(`notes/x.txt` → `x.txt`); `apply_file_to_memory` defaults both that way. The frame
name is `file_` + the percent-encoded relative path (`file_notes%2Fx.txt`; a root
file keeps `file_x.txt`). Two folders can therefore both hold `README.md` with
two independent frames, and rename/delete/edit find a frame through its
`file_safe_name` slot, never via a basename. CSV row children embed the parent's
encoded stem (`file_notes%2Fpeople.csv_row_1`). A rename updates `file_name`,
`file_safe_name`, the frame name and its CSV row names; `init_db` backfills
legacy basename-named nested frames once (frame ids do not change, so links
survive). Old episodes still quote the old name; that is history, and the fuzzy
resolver ("Why this bites") still reads it.

## The two names of every file

Every uploaded file has **two** names, and conflating them is the #1 source of
file bugs:

| What | Example | Where it lives |
|------|---------|----------------|
| **Frame name** | `file_characters%2Fthe_trickster.md` | SQLite `frames.name` (UNIQUE) |
| **Disk path** (`file_safe_name` slot) | `characters/the_trickster.md` | `/app/data/` in the container |
| **Display name** (`file_name` slot) | `the_trickster.md` | the Files UI |

- **Disk path = the sandbox-relative path**, each component sanitized only where
  the filesystem forces it (spaces / unsafe characters become `_`). No timestamp,
  no numeric prefix.
- **Frame name = `file_` + percent-encoded relative path.** It is readable on
  purpose and unique across folders (`frames.name` is UNIQUE); identical paths
  merge into the same frame. A root file keeps `file_<name>` exactly.
- The `file_name` slot stores the display name — the **basename** (`notes/x.txt` →
  `x.txt`), never a path, and not the same as `file_safe_name` for a nested file.

### Why this bites (the logged bug)
The model reads uploaded files via `read_file`. It frequently quotes the
**frame name** (`file_subscribers_active.csv`) as the `path` argument. A literal
sandbox lookup of that path fails — the disk file has no `file_` prefix.

Past conversations also compound this: old episodes and summaries quote names
that no longer exist verbatim (renames, the pre-name-preservation `upload_<ts>_<name>`
disk naming), and the model recalls those too.

**`execute_read_file` therefore resolves a `path` in this order:**
1. literal sandbox path (`subscribers_active.csv`)
2. as an upload frame name: `file_<basename>` or a path-qualified nested name → its `file_safe_name` slot
3. with a leading `file_` prefix stripped (covers historical `upload_…` disk names)
4. a **unique fuzzy match** against the user's uploaded files (same extension
   plus exact/suffix name containment or ≥2 shared non-numeric tokens), so names
   quoted in old conversations still resolve. Only a *unique best match* is
   accepted — never a guess.

On total failure the error names the available files so the model can
self-correct with `list_files()` instead of retrying blindly.

## What the model is told about files

`format_memory_context` (in `retrieval.py`) renders file frames specially:

- Metadata slots are shown (`file_name`, `file_size`, `file_ext`, `row_count`,
  `columns`, …).
- File frames get an explicit pointer:
  `read full contents: read_file(frame_name="file_…") or read_file(path="…")`

The system prompt (both functional and introspective branches in
`llm_client.py`) reinforces: a memory preview is a hint, never the full contents.

**Memory holds what a file *is*, never what it *contains*.** The bytes live in the
sandbox and are read verbatim. Content slots (`file_content`, `file_content_preview`)
are **refused at write time** by `upsert_slot`, which raises
`FileContentInMemoryError` — not merely excluded from the prompt. That distinction
matters: exclusion at render time left a stale copy in the database, and `read_file`
had a fallback that served it when a file was missing, so the model answered from a
truncated preview believing it had read the file. The refusal is at the store because
every writer funnels through it, so a new call site cannot reintroduce the copy.

## Memory shape of an upload

One frame per uploaded file (`frames.name = file_<encoded path>`, `source_type=file_upload`):

- `file_name` / `file_ext` / `file_size` / `file_safe_name`
- `file_profile` — a deterministic shape (see "The file profile" below), so
  "what is this file and where are the gaps?" is a memory read.
- CSV extras when the file is a CSV: `row_count`, `columns`, plus up to
  `CSV_MAX_ROW_FRAMES` (default 100) `csv_row_<n>` child frames for small-CSV
  recall/edit. Row data beyond the cap stays on disk, read via `read_file`.
- Entity slots from key extraction are capped at `FILE_MAX_ENTITY_SLOTS` (50).

No content slot is stored. The upload *response* still carries a `content_preview`
field so the UI can show what was received, but it is never written to memory.

Large files are never fully embedded; the frame embeds metadata only.

## The file profile (computed, not inferred)

`pipeline/file_profile.py` computes a profile at the one write path,
`apply_file_to_memory`, and stores it as a `file_profile` slot (JSON). It is
arithmetic over the bytes, not a model's guess — the model kept hand-rolling
"~92% radio, ~8% venue" and getting it wrong, and a computed number cannot be
wrong the same way.

- **Delimited** (csv/tsv): `rows`, `columns`, per-column `distinct` counts, and —
  for a column with few distinct values and not every row unique — its value
  `categorical` distribution (the top few values, bounded).
- **JSON**: `keys` and the `sizes` of nested arrays/objects, or `items` and
  `item_keys` for an array.
- **Markdown**: `headings` plus line/word counts. **Plain text**: lines/words/chars.
- **Unparseable input degrades** to a size/line shape rather than failing the write.

`format_memory_context` renders it as a compact `profile:` line on the file frame
(never as raw JSON), so a retrieved file arrives with its shape attached. Because
it holds *shape* and not *content*, it is allowed where `file_content` is refused
(see the store's content-slot guard) — the bounded categorical distribution is the
only place a value appears, and it is a count, not the file.

## Re-upload / merge semantics

- `frames.name` is UNIQUE → uploading a file whose name already exists **merges
  into the existing frame** and overwrites the single disk copy.
- CSV row children are rebuilt on merge (old `part_of` children pruned first).

## Delete semantics

- Uploaded files are **hard-deleted** as a cluster: `DELETE /files/{frame_id}` /
  `delete_file` tool remove the disk copy *and* the frame *and* the `file_*`
  slots *and* associated row frames / associations.
- `forget_frame` (priority → 0) is an explicit memory forget, not file deletion.
- Schedule, facts, episodes, and unrelated memory survive a file delete.

## Files page (UI)

- **The browser is the sandbox tree.** `FileGrid` reads
  `GET /files/browse?path=` for the current folder (empty string is root),
  renders subfolders first and then files, and keeps the folder in the URL
  (`/files?path=characters/villains`). Breadcrumb segments navigate back;
  `/files?file=<frame_id>` still opens a tracked file and
  `/files?file_path=<relative path>` opens an untracked one. New folder creates
  inside the current folder; `UploadZone` uploads into it and states the
  destination. Folder rows navigate; every delete opens a confirmation modal,
  and folder delete fetches `include_counts=true` first so it can say how many
  files are inside before calling `DELETE /files/path?recursive=true`.
- Rows show Name (folder icon, or extension icon + basename), Size, Date and
  Actions. `file_size` and `modified` come from disk (`stat`) — browsing never
  reads or caches content — and a missing size reads `—`. Untracked rows
  (`frame_id: null`) download/open through `/files/raw*` and delete through
  `/files/path`; tracked rows keep `/files/{frame_id}/download` and frame-based
  delete.
- The viewer displays the relative path (`/characters/the_champion.md`), loads
  tracked files by frame id and untracked files through `/files/raw`, and its
  Rename modal edits only the basename (folder and extension are kept): tracked
  rename uses `PATCH /files/{frame_id}`, untracked rename uses `POST /files/move`.
- `GET /files/list` carries `file_name`, `file_ext`, `file_size`, and `path`
  alongside the frame. `file_ext` picks the row icon and extension labels;
  without metadata every size used to render as `NaN`.
- Chat filename mentions link known files to the Files page. Nested files are
  matched by their relative path; duplicate basenames in two folders are linked
  only by path (`characters/hero.md`), and an ambiguous bare basename stays plain
  text rather than linking the wrong file. A unique nested basename still links
  from prose, and its title shows the path.
- `GET /files/{frame_id}/download` serves the **original bytes** with
  `Content-Disposition: attachment`. Download must not go through
  `GET /files/{frame_id}/content`: that route decodes as UTF-8 with
  `errors="replace"`, so a binary document (PDF, docx) comes back as garbage.
- The viewer previews only text extensions (`FileViewer.TEXT_EXTS`); anything
  else shows "No preview" with a download link rather than decoding bytes as
  text. `.md`/`.markdown` render as sanitized HTML (`marked` + `DOMPurify`).
- `.html` renders in a **sandboxed iframe**, never in the app document. The
  iframe carries `sandbox="allow-scripts"` and deliberately **not**
  `allow-same-origin`, so the document gets an opaque origin: it cannot read the
  app's storage, call the memory API, or reach `window.parent`. `sandboxedHtml`
  (`frontend/src/utils/htmlPreview.ts`) injects a CSP that forbids network egress,
  because a sandbox alone still permits `<img src="https://…">` — a report that
  phones home breaks the no-telemetry rule even when the file is otherwise
  harmless. **Do not render agent-authored HTML with `innerHTML`**, even
  sanitized: DOMPurify is a tag allowlist that is bypassed periodically, and the
  blast radius here is the whole brain — with `AUTH_ENABLED=false` there is no
  auth in front of the API, and with it on the API is still reachable by the
  signed-in member.
- **Open in browser (HTML only).** HTML/HTM rows and the viewer header expose a
  link to `/html-preview?file=<frame_id>&path=<relative path>` (tracked) or
  `/html-preview?path=<relative path>` (untracked) with
  `target="_blank" rel="noopener noreferrer"`. The preview tab (`HtmlPreviewPage`)
  re-reads the current bytes from disk and renders them in the same opaque-origin
  sandboxed iframe/CSP described above; it never uses the API's raw inline route
  as a top-level same-origin document. `/html-preview` is a page route outside the
  `/files/` API prefix so Caddy/Vite/the backend SPA fallback all serve the app.
- The in-place editor textarea fills the viewer panel's available vertical space
  (`flex: 1; min-height: 0`) while the Save/Cancel row stays anchored below.
- Deleting goes through a confirmation modal — the row button opens it; a file
  confirm calls `DELETE /files/{frame_id}` (tracked) or `DELETE /files/path`
  (untracked), and a folder confirm calls `DELETE /files/path?recursive=true`.

## Directory paths and the path API

Paths are POSIX-style paths relative to the active account's sandbox root
(``""`` is the root). The Files API and the path helpers share one validator
(`filesystem.normalize_sandbox_relative` / `resolve_sandbox_path`): absolute paths,
backslashes, NUL bytes and any `..` segment are refused; traversal and escaping
symlinks are rejected before disk access; the legacy first-account root reserves the
top-level `users/` tree (other accounts' sandboxes) from listing and every path
operation.

- `GET /files/browse?path=<folder>&user_id=…` lists one folder from disk
  (`{path,parent,folders,files}`), enriching files that have a frame with
  `frame_id`/`file_name`/`source_type`. Untracked files appear with
  `frame_id: null`; a frame whose file is missing is not shown. Dotfiles and
  symlinks are omitted by default (`include_hidden=true` shows dotfiles);
  `include_counts=true` adds each folder's recursive file count for delete
  confirmation. Listing reads metadata (`stat`) only — never file contents and
  never creates frames.
- `POST /files/folders {path, parents}` creates a folder; `POST /files/move
  {from_path, to_path}` moves/renames a file or folder (frames under the path are
  repointed; destination parent must exist); `DELETE /files/path?path=&recursive=`
  deletes a file/folder (non-empty folders need `recursive=true`; frame clusters for
  every removed file are pruned). Moving a folder into itself, moving/deleting the
  root, and any path outside the root are refused.
- `POST /files/upload?path=<folder>&user_id=…` uploads into an existing folder; the
  filename is sanitised to a basename as before, and the frame records the full
  relative path.
- `GET /files/raw?path=` and `GET /files/raw/download?path=&inline=` read/serve a
  file by relative path, tracked or untracked, always from current disk bytes (no
  content slot or cache). `PATCH /files/{frame_id}` keeps the original shared
  rename contract (`new_name` is a basename within the same folder unless it
  contains a slash); the browser's rename modal sends a bare basename.
- `GET /files/list` and search now include the relative `path` alongside the
  existing frame fields.

## Indexing files on disk (H5)

Files dropped or mounted into the sandbox start with no frame (`frame_id: null` in
the browser). `pipeline/file_index.py` reconciles them into memory without
caching their contents:

- **Rules shared with the browser.** `filesystem.walk_sandbox_files()` uses the
  same visibility predicate as `list_directory`: dotfiles/hidden folders are
  skipped, symlinks are never followed, and the legacy first-account root's
  reserved `users/` subtree is never scanned.
- **One writer, metadata only.** New and changed files go through
  `apply_file_to_memory` with `source_type="file_index"` (in
  `FILE_FRAME_SOURCE_TYPES`), so they get a path-qualified frame, basename
  `file_name`, `file_safe_name`, `file_ext`, `file_profile`, capped `entity_*`
  slots and CSV row children — the same shape as upload. No `file_content` or
  preview slot is written; reads still come from disk via `read_file`.
- **Cheap change detection.** A derived `file_mtime` slot (nanoseconds) plus the
  existing `file_size` marker lets a later pass skip unchanged files without
  reading or extracting them. A changed file updates the same frame and its
  metadata; a missing file's frame is reported as **stale** and is never pruned
  automatically.
- **Unsupported binaries are skipped.** Binary documents (`pdf`, `docx`, `xlsx`,
  `xls`, `pptx`, `odt`, `ods`, `odp`, `rtf`) go to their extractors; other files
  pass a 4 KB UTF-8/control-byte sniff first, so images, video, archives and
  other binary payloads are reported as `binary` and never handed to text
  extraction. Files larger than a pass's byte budget are reported as
  `too_large` (reading them by path is still unaffected).
- **Bounded and resumable.** Settings `FILE_INDEX_MAX_FILES_PER_PASS` (25) and
  `FILE_INDEX_MAX_BYTES_PER_PASS` (25 MB) bound one pass. A cursor in the
  `file_index_state` system frame resumes a budget-exhausted sweep on the next
  scheduler cycle; a complete pass resets it for a fresh sweep. The scheduler
  runs the pass per account every `FILE_INDEX_INTERVAL_HOURS` (default 6; 0
  disables the timer).
- **Explicit Index now.** `POST /files/index?user_id=…`, CLI
  `assistant files index [-u USER]`, and the Files page **Index now** button run
  the same bounded pass and report indexed/skipped/stale counts (the button
  refreshes the grid via `files-changed`). Opening the browser never triggers
  indexing by itself.

## Sandbox rules

- All ops route through `pipeline/filesystem.py`: `SANDBOX_ROOT = /app/data`,
  path-traversal and symlink-escape checks, `sandbox_max_glob_results`.
- **The root is per account (P4).** The first account (id 1) keeps
  `/app/data`, because the migrated brain's file frames reference paths that
  already exist there; every other account gets `/app/data/users/<id>`. The root
  is bound for the duration of a request/turn (and a scheduled run), so two
  members in flight cannot see each other's files. See `IDENTITY.md`.
- **No file-size limits.** Upload, read, and write are uncapped: this is a local,
  disk-backed project, so the user's disk is the limit. The deleted
  `sandbox_max_file_size` / `sandbox_max_read_size` knobs are gone, as is
  `SizeLimitError`. Do not reintroduce a cap as a "safety" measure — it was a
  policy on the user's own files, and it is why a 6.7 MB PDF that uploaded fine
  could not then be read.
- `read_file` returns document text through `extract_file_content` (the same
  extractor upload uses), not raw bytes: reading a PDF as UTF-8 yields garbage.
  The rule is **extract whenever an extractor exists**; only formats with none
  (`txt`, `md`, `log`, `yaml`, `yml`) are read directly. That includes
  `xml`/`eml`, which are text but whose extractors strip markup or parse the
  message — reading those raw would hand the model tags or MIME boundaries
  instead of the content. **`ics` and `html` are the exceptions**: their
  extractors produce a summary (the calendar's events; the page's text with every
  tag stripped), and a summary cannot be edited back into a document. `read_file`
  returns those raw (see `READ_RAW_EXTS` in `tool_executor`). The rule is
  **a format `write_file` can produce must be readable as source** — otherwise
  the model can create a file it cannot then use. A live turn asked to rewrite a
  `.html` template was handed the stripped text (`Morning Brief :root{--bg:…`)
  and wrote it back inside a `<p>`.
- The only bound is the **model's context window** on what `read_file` returns: a
  single result is capped at a fraction of the window (`_read_char_limit`), so one
  read cannot fill it. A capped read carries an **actionable** marker — the line
  range, the true total, and the exact `read_file(path=…, offset=…)` call to read
  on — so the model knows it saw a fragment and how to get the rest.
  `read_file(path, offset=, limit=)` pages by line. The file on disk is never
  truncated.
- The brain — the SQLite DB, its `backups/`, and `.assistant-brain` bundles — lives
  in a **separate volume mounted at `/app/brain`**, not in the sandbox. So
  `list_sandbox_files("**/*")` sees only user files, and `list_files` still
  enriches from frames (only `file_upload` / `file_create` / `download` /
  `file_index` frames with metadata are reported — the shared
  `FILE_FRAME_SOURCE_TYPES` set).

## Host-visible sandbox

The file sandbox root (`/app/data`) **is** a folder on the host, bind-mounted in,
so you can open, edit, and drop files with your own tools while the agent reads
them. Every file the agent already had is there, and every file it creates appears
there. No code special-cases it — the tools reach host-dropped files at paths
relative to the sandbox root (`read_file("notes.md")`, `glob("mail/**/*.eml")`).

- **The brain is not in the sandbox.** The DB and its backups live in a separate
  named volume mounted at `/app/brain` (`DATABASE_PATH`); the bind covers only
  `/app/data`. So exposing the sandbox never exposes or duplicates the brain, and
  the DB file itself never moves between hosts — only its mount point changes.
- **Configured per environment.** Dev defaults to `~/Documents/Agent/Development`
  and prod to `~/Documents/Agent/Production`, so two assistants never share files.
  `SANDBOX_DIR_DEV` / `SANDBOX_DIR_PROD` override one environment; `SANDBOX_DIR`
  overrides both at once.
- **Upgrading an existing install.** The DB and its backups are in the
  `assistant-data` volume as before — now mounted at `/app/brain` — and the DB file
  itself never moves. But the **user files** that used to sit beside it do not
  appear in the sandbox until you copy them out once. The originals stay in the
  volume, so nothing is lost:

  ```bash
  docker exec assistant-backend sh -c \
    "cd /app/brain && tar cf - --exclude='*.db' --exclude='*.db-*' \
     --exclude='*.assistant-brain' --exclude='backups' ." \
    | tar xf - -C ~/Documents/Agent/Production
  ```
- **Host-dropped files start without a frame.** `glob` finds them, `read_file`
  resolves them by path, and `list_files` lists them for a normal user call
  alongside file frames, with `frame_id: null` and the relative `path` (the
  active account's sandbox root scopes the disk scan). Until the file-index pass
  runs (scheduler timer or Index now), they carry no memory; indexing turns them
  into ordinary `file_index` frames (see "Indexing files on disk") without
  copying content into a slot.
- **A host edit does not refresh memory.** `read_file` reads the current bytes, so
  an answer is current, but the cached `file_profile` / `file_size` (built at
  upload/write time) can lag until the file is written through the app again.
- **Permissions:** the container runs as uid `1000`; on Linux the host folder must
  be writable by it (Docker Desktop on macOS/Windows maps this).

## Ownership

File frames are owner-scoped (`owner_user_id`). `read_file` / `list_files`
filter by `list_frames(owner_user_id=user_id)`, and read/delete check ownership
before touching the disk copy. Note: `owner_user_id=None` means "not scoped" —
old index frames like `uploaded_files` can carry stale references (see below).

## Known sharp edges

- **Stale names in history.** Old episodes/summaries and the old `uploaded_files`
  index frame can quote pre-rename names. Resolution step 4 turns those into
  correct reads; consider cleaning the index frame's `file_list` slot when a
  file is renamed or deleted.
- **`read_file` result size.** The tool result is re-sent into the model's
  context, so `_bounded_for_model` caps what the model *sees* per turn at
  `_read_char_limit()` — a fraction of `CHAT_NUM_CTX`, not a flat number — with an
  actionable marker naming the line range and the next page. This is a
  context-window bound, not a file-size limit: the file is stored and read whole,
  and nothing is refused at any size.
- **Embedding model drift.** Frames may carry embeddings under a different
  `embedding_model` than the runtime default (the current default is
  `qwen3-embedding:0.6b`, 1024-dim; older data may still carry
  `nomic-embed-text`, 768-dim). Never re-embed a frame under a new model
  without confirming the vector dimension matches the store (`sqlite-vec`
  searches dimension-sensitively).
- **`fetch_url` / sandbox files.** Tool-created files (`write_file`) get
  `file_create` frames and downloaded files (`download_file`) get `download`
  frames; both resolve the same way as uploads.

## Regression tests

`assistant/tests/test_tools.py`:
- `test_read_file_resolves_frame_name_given_as_path` — frame name passed as path.
- `test_read_file_resolves_stale_frame_name_from_old_conversation` — the logged
  stale-name bug (`file_upload_2026…_subscribers_active.csv` → current frame).
- `test_read_file_miss_reports_available_files` — failure names existing files.

`assistant/tests/test_retrieval.py`:
- `test_format_memory_context_file_frame_points_to_read_file` — previews never
  leak into the prompt; file frames carry a `read_file` pointer.

`assistant/tests/test_files.py`: exact-name storage, re-upload overwrite,
entity cap, frame-name readability, delete cascade, row-frame cap.

`assistant/tests/test_ics_writer.py`: a model-written `.ics` document is used
as-is (timed + all-day, timezone preserved), the prose fallback, and the
`BEGIN:VCALENDAR`-in-a-DESCRIPTION regression.

`assistant/tests/test_file_rename.py`: rename moves the disk file and its frame
together, and refuses an overwrite or an extension change.

`assistant/tests/test_files.py` (`TestHierarchicalFileBrowserApi`): folder
browsing, frame enrichment and untracked listing, upload targets, path moves and
deletes, reserved `users/`/symlink refusal, and `list_files` returning untracked
files with `frame_id: null` plus `download` frames.

`frontend/src/utils/fileLinks.test.ts` + `components/chat/fileMentions.test.tsx`:
path-aware mention links, duplicate basenames across folders, and unambiguous
nested basenames.

`assistant/tests/test_file_index.py`: indexing host-dropped files through the
shared writer without content slots, hidden/symlink/reserved-`users/` exclusion,
unchanged second-pass no-op, changed-file refresh, bounded cursor/resume,
stale-frame reporting without pruning, oversized/binary skips, account-root
scoping, and the scheduler helper. `test_files.py` also covers
`POST /files/index` and the browser enrichment.

`assistant/tests/test_append_search_file.py`: `append_file` creates then grows
without reading, inserts a separator before a newline-less last line, and refuses
a binary document; `search_file` finds a line by number, reports absence as a
clean zero, honors case and regex, caps and labels a large result, and reports an
invalid regex; and dedup as composition (search → append only what is missing).