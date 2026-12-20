/**
 * The file formats the backend accepts, in one place.
 *
 * This mirrors `SUPPORTED_UPLOAD_EXTS` and `IMAGE_UPLOAD_EXTS` in
 * `assistant/backend/pipeline/files.py`. The two drifted once: `UploadZone`
 * offered the full set while `InputBar` offered six, so the attach button
 * silently refused formats the assistant supports. An `accept` that
 * under-declares is a bug the user sees as "it won't take my PDF";
 * over-declaring is worse, because the file is accepted and then fails later.
 * Deriving both from one list — and asserting it against the backend — is the
 * fix.
 *
 * Legacy Word/PowerPoint binaries (`.doc`/`.ppt`) are deliberately absent: there
 * is no good offline pure-Python reader, and the backend asks the user to
 * re-save as `.docx`/`.pdf`. Legacy Excel (`.xls`) is supported, via xlrd.
 *
 * Formats dropped from this set (`.rtf`, `.eml`, `.tsv`, `.xml`) remain
 * READABLE by the backend for files already on disk — they are simply no longer
 * accepted for new uploads. This list is the upload allowlist, not the read set.
 *
 * Local images (`png/jpg/jpeg/webp`) are upload-only for qwen4 vision; they are
 * memory metadata and are sent transiently to the local model, never stored as
 * text content.
 */
export const SUPPORTED_UPLOAD_EXTS = [
  'txt',
  'md',
  'html',
  'csv',
  'json',
  'geojson',
  'ics',
  'pdf',
  'docx',
  'odt',
  'xlsx',
  'xls',
  'ods',
  'pptx',
  'odp',
] as const

export const IMAGE_UPLOAD_EXTS = ['png', 'jpg', 'jpeg', 'webp'] as const

/** Every extension the backend upload endpoint accepts (documents + images). */
export const ALL_UPLOAD_EXTS = [
  ...SUPPORTED_UPLOAD_EXTS,
  ...IMAGE_UPLOAD_EXTS,
] as const

/** The value for an `<input type="file">` `accept` attribute. */
export const ACCEPT_ATTR = ALL_UPLOAD_EXTS.map((e) => `.${e}`).join(',')

/** True when the assistant accepts this extension (lower-case, no dot). */
export function isSupportedUploadExt(ext: string): boolean {
  return (ALL_UPLOAD_EXTS as readonly string[]).includes(ext.toLowerCase())
}

/** True when this upload is a local vision image (not a text/document file). */
export function isImageUploadExt(ext: string): boolean {
  return (IMAGE_UPLOAD_EXTS as readonly string[]).includes(ext.toLowerCase())
}
