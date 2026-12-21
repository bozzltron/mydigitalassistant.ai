# Image input (qwen4 vision)

qwen4 is a local vision-language model: it **understands** images passed as input
and returns text. It does **not** generate images, and the app has no
text-to-image feature or model.

## What works

- **Upload formats:** `png`, `jpg`, `jpeg`, `webp` (`IMAGE_UPLOAD_EXTS` in
  `pipeline/files.py`, mirrored by `frontend/src/utils/uploadFormats.ts`).
  Uploads are validated by magic bytes before writing; unsupported or
  magic-byte-invalid images are rejected. A file with a valid image header but
  corrupt payload is accepted at upload and skipped as unreadable when loaded for
  the model. Files page uploads and chat attachments share the same
  `/files/upload` path.
- **Chat attachment flow:**
  1. The input bar uploads the image through `POST /files/upload` (bytes as
     multipart, never text), creating a normal file frame.
  2. The chat request carries the frame reference (`frame_id`/`frame_name`), not
     base64 content.
  3. The backend reads the current image bytes from the active account's sandbox
     on the server and passes up to four base64 images on the current user
     message's Ollama `images` field for the turn (local Ollama only).
  4. The assistant's reply is plain text as usual; the attached image's bytes are
     not written into memory slots or episode content, and only the current turn
     carries the image (later turns use the file reference + normal memory).
- **Memory stays references:** an image frame stores metadata (`file_name`,
  `file_safe_name`, `file_ext`, `file_size`, `file_profile` of kind `image`) and
  no `file_content`/preview slot or entity slots. Reading from disk remains the
  only way to get the bytes.
- **Local limits:** no cloud calls, no telemetry, no external image service; one
  chat turn sends at most four images. Images are not accepted as `write_file`
  output.
- **No image generation:** qwen4 generates text answers about the image. If
  text-to-image is wanted later, that needs a separate local image-generation
  model and a separate design (no cloud APIs or external services).

## Verification checklist

1. Attach a PNG/JPEG/WebP in chat and ask a question about it; qwen4 answers from
   the image.
2. Attach five images: the turn proceeds with the first four and logs a warning
   for the extra one.
3. Upload unsupported bytes (e.g. `.png` with a non-image header):
   `POST /files/upload` returns `400 invalid image data`; nothing is written.
4. Check Files page: the image is listed with metadata and opens/downloads; its
   memory frame has no content/entity slots.
