# API reference

**Generated** by `scripts/garden.py --sync-docs` from the app's own route table.
Do not edit: edit the handler's docstring and re-run. `test_garden_drift.py` fails
when this file disagrees with the code, so a stale copy cannot land.

Auth, error shapes and the pipeline behind these routes are in `docs/PIPELINE.md`
and `assistant/AGENTS.md`; this file only answers "what paths exist".

| Method | Path | Purpose |
|---|---|---|
| `DELETE` | `/conversations/{session_id}` | Delete a conversation session and its episodes (soft delete). |
| `DELETE` | `/files/path` | Delete a sandbox file or folder; a non-empty folder needs recursive=true. |
| `DELETE` | `/files/{frame_id}` | Delete a file frame and its associated file. |
| `DELETE` | `/tasks/{task_id}` | Soft-delete one of the caller's tasks. |
| `GET` | `/alerts` | Get alerts for a user (learning monitor). |
| `GET` | `/alerts/{alert_id}/conversations` | Conversations an alert could be resolved in, for the selector. |
| `GET` | `/assistant/name` | Return the assistant's own name, from the identity_name frame if set. |
| `GET` | `/auth/me` | Who is signed in. Returns `auth_enabled: false` when the login layer is off. |
| `GET` | `/brain-ui` | Serve the brain visualization interface (SolidJS SPA). |
| `GET` | `/calendar` | The calendar as JSON: events from the `.ics`, tasks projected from memory. |
| `GET` | `/chat-ui` | Serve the web chat interface (SolidJS SPA). |
| `GET` | `/chat/session/{session_id}/download` | Export a whole conversation as a plain-text transcript (attachment). |
| `GET` | `/chat/session/{session_id}/messages` | Conversation turns for a session, oldest first — chat UI restore. |
| `GET` | `/chat/session/{session_id}/summary` | The stored summary of a conversation, if one exists. |
| `GET` | `/chat/status/{turn_id}` | Live pipeline stage for an in-flight turn (polled by the chat UI). |
| `GET` | `/conversations/trash` | List all soft-deleted conversations for a user (trash can view). |
| `GET` | `/conversations/{session_id}/details` | Get details for a conversation session. |
| `GET` | `/db/backups` | List available backup files in the data volume. |
| `GET` | `/db/size` | On-disk size of the main database file. |
| `GET` | `/docs` | FastAPI's interactive docs (framework-owned) |
| `GET` | `/docs/oauth2-redirect` | FastAPI's OAuth2 redirect for /docs (framework-owned) |
| `GET` | `/email/outbox` | The signed-in account's recent sends and failures (no message bodies). |
| `GET` | `/favicon.ico` | The favicon. Browsers ask for `.ico`, so that request is answered with the SVG. |
| `GET` | `/favicon.svg` | The favicon. |
| `GET` | `/files/browse` | List one sandbox folder: subfolders and files, enriched with frame metadata. |
| `GET` | `/files/list` | List all file frames for a user. |
| `GET` | `/files/raw` | Read a sandbox file by relative path (tracked or not) for the viewer. |
| `GET` | `/files/raw/download` | Serve a sandbox file's original bytes by relative path (tracked or not). |
| `GET` | `/files/search` | Search uploaded files by query, optionally filtered to one file type. |
| `GET` | `/files/{frame_id}` | Get file details and content by frame ID. |
| `GET` | `/files/{frame_id}/content` | Get file content by frame ID for download. |
| `GET` | `/files/{frame_id}/download` | Serve the stored file's original bytes. |
| `GET` | `/health` | Health check. Verifies Ollama is reachable and reports the model fleet. |
| `GET` | `/healthz` | Liveness probe: is this process up and serving? |
| `GET` | `/image-proxy` | Fetch a remote image server-side and return it. |
| `GET` | `/map` | The named map as a FeatureCollection, or an empty one when the file is absent. |
| `GET` | `/map/files` | The sandbox's GeoJSON files — what the page's picker offers. |
| `GET` | `/memory/associations` | List all associations (edges) for the brain graph. |
| `GET` | `/memory/conflicts` | Belief conflicts, optionally filtered by `status` (`pending`/`auto_resolved`). |
| `GET` | `/memory/frames` | List all frames in memory. Optionally filter by type and owner. |
| `GET` | `/memory/frames/by-name/{name}` | One frame by name. 404 when no frame holds that name. |
| `GET` | `/memory/frames/{frame_id}` | One frame by id. 404 when it does not exist. |
| `GET` | `/memory/frames/{frame_id}/associations` | Get all associations (incoming + outgoing) for a specific frame. |
| `GET` | `/memory/frames/{frame_id}/slots` | Every slot on one frame, at its stored confidence. |
| `GET` | `/memory/search` | Search memory for everything known about a topic. |
| `GET` | `/og-preview` | Fetch Open Graph metadata for a URL. |
| `GET` | `/openapi.json` | the OpenAPI schema FastAPI generates (framework-owned) |
| `GET` | `/redoc` | FastAPI's ReDoc renderer (framework-owned) |
| `GET` | `/search` | Search frames by similarity. |
| `GET` | `/settings` | Frontend-facing settings: the Brave toggle and the map page. |
| `GET` | `/tasks/list` | List the caller's scheduled tasks. |
| `GET` | `/trash.svg` | The delete icon. Static assets are served here rather than through the SPA. |
| `GET` | `/users` | Every household member (the brain's owner is the only one in a per-account brain). |
| `GET` | `/users/{user_id}` | One household member. 404 when the id does not exist. |
| `GET` | `/users/{user_id}/episodes` | A user's episodes, newest first, capped by `limit` (1–500). |
| `GET` | `/users/{user_id}/sessions` | List all conversation sessions for a user. |
| `GET` | `/{path:path}` | Serve the SolidJS SPA for any unmatched path. |
| `PATCH` | `/conversations/{session_id}/title` | Update conversation title. |
| `PATCH` | `/files/{frame_id}` | Rename a file and its memory frame (the Files-page rename action). |
| `PATCH` | `/tasks/{task_id}` | Change a task's prompt, pause/resume it, or pick its model tier. |
| `POST` | `/alerts/read-all` | Mark all alerts as read for a user. |
| `POST` | `/alerts/{alert_id}/acknowledge` | Close an alert the user has received and has nothing to add to. |
| `POST` | `/alerts/{alert_id}/open` | Attach an alert to a conversation so it can be resolved there. |
| `POST` | `/alerts/{alert_id}/read` | Resolve an alert. |
| `POST` | `/alerts/{alert_id}/reopen` | Put an acknowledged alert back in the open set. |
| `POST` | `/auth/login` | Sign a household member in and open their brain. |
| `POST` | `/auth/logout` | Revoke the current session and clear its cookie. |
| `POST` | `/auth/recover` | Reset a password using the account's recovery key. |
| `POST` | `/chat` | Send a message to the assistant. Returns the response with trace info. |
| `POST` | `/chat/cancel/{turn_id}` | Stop an in-flight turn: cancel its task, so the blocking LLM call and the |
| `POST` | `/chat/stream` | Send a message to the assistant with streaming response (SSE). |
| `POST` | `/conversations/new` | Create a new conversation session for a user. |
| `POST` | `/conversations/{session_id}/restore` | Restore a soft-deleted conversation. |
| `POST` | `/correction` | Submit a natural-language correction. |
| `POST` | `/db/backup` | Create a backup of the SQLite DB in the data volume. |
| `POST` | `/db/restore` | Restore the SQLite DB from a backup file in the data volume. |
| `POST` | `/email/test` | Send one test message to the household address (or an allowlisted one). |
| `POST` | `/feedback` | Submit feedback (reaction or correction) for an assistant message. |
| `POST` | `/files/folders` | Create one folder inside the sandbox (parents=false requires its parent). |
| `POST` | `/files/index` | Run one bounded indexing pass for files already on the sandbox disk. |
| `POST` | `/files/move` | Move or rename a sandbox file/folder; tracked file frames follow the path. |
| `POST` | `/files/upload` | Upload and process a file into a sandbox folder. |
| `POST` | `/memory/conflicts/{conflict_id}/resolve` | Manually resolve a conflict by setting the slot to a specific value. |
| `POST` | `/memory/frames/{frame_id}/forget` | Soft-delete a frame by setting priority to 0. |
| `POST` | `/memory/slots/{slot_id}/forget` | Soft-delete a slot by setting priority to 0. |
| `POST` | `/summarize` | User-initiated summarization of a conversation session. |
| `POST` | `/tasks/create` | Create a task, or update the one already carrying this name. |
| `POST` | `/tasks/improve-prompt` | Critique and rewrite a standing task prompt (P3 · T1). |
| `POST` | `/tasks/run-due` | Trigger execution of all due scheduled tasks. |
| `POST` | `/tasks/run-now/{task_name}` | Run a specific scheduled task by name immediately (run_now). |
| `POST` | `/transcribe` | Transcribe an audio blob using local Whisper. |
| `POST` | `/users` | Create a new household user. |
| `PUT` | `/files/{frame_id}/content` | Save edited text back to a file (the Files-page editor). |
| `PUT` | `/map` | Replace the named map with the posted FeatureCollection. |
