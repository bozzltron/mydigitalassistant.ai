# Spelling and grammar help in input fields

The app relies on the browser's native spelling assistance for prose inputs — no
extension, cloud grammar service, or telemetry is involved. This page records what
the app can request from the browser and how to verify it.

## What the standards allow

- **Spelling:** the portable control is the HTML global `spellcheck` attribute
  (`spellcheck="true"` / `"false"`) on `<textarea>`, text `<input>`, and
  `contenteditable` elements. It is a hint; the browser/OS setting decides whether
  underlines appear. `lang="en"` selects the dictionary and is set on the root
  document (`<html lang="en">`) and explicitly on prose fields.
- **Grammar:** there is **no standard HTML attribute that requests grammar
  checking**. Grammar support depends on the browser/OS (for example macOS/Safari
  system grammar checking, or browser spelling/grammar settings) and the user's
  configuration. The app does not add third-party grammar extensions or cloud APIs.
- **Non-standard hints:** `autocorrect` is Safari/WebKit-specific, not portable;
  `writingsuggestions` controls browser writing suggestions, not spelling or
  grammar. The app does not rely on either.

## Input audit

| Input | Field | Spellcheck |
|-------|-------|------------|
| `chat/InputBar.tsx` | Chat composer (`#msg-input`) | `true`, `lang="en"` |
| `chat/Message.tsx` | Correction panel | `true`, `lang="en"` |
| `tasks/TaskForm.tsx` | Standing task prompt (`#task-prompt`) | `true`, `lang="en"` |
| `tasks/TasksPage.tsx` | New task name and prompt | `true`, `lang="en"` |
| `tasks/PromptImprover.tsx` | Editable suggested prompt | `true`, `lang="en"` |
| `maps/MapPage.tsx` | Point description ("What is here?") | `true`, `lang="en"` |
| `ui/EditModal.tsx` | Conversation title | `true`, `lang="en"` |
| `files/FilesPage.tsx` | New folder name | `false` (path/name) |
| `files/FileViewer.tsx` | File editor and rename input | `false` (code/path) |
| `brain/BrainPage.tsx` | Memory topic search | `false` (filter) |
| `auth/LoginPage.tsx` | Account name and recovery key | `false` (identifier/token); password inputs left untouched |
| `ui/TopBar.tsx`, `files/UploadZone.tsx`, `chat/InputBar.tsx` | Colour/range/checkbox/file inputs | not applicable |

## Manual verification checklist

Native underlines cannot be checked in jsdom, so verify in a real browser with
spelling enabled:

1. **Chrome / Edge (macOS or Windows):** enable *Settings → Languages → Check
   spelling as you type* (and grammar checking if the browser/language offers it).
   Type a misspelling in the chat composer, task prompt, correction box and
   conversation-title modal — each should underline; the folder-name, rename,
   file-editor and memory-search fields should not.
2. **Safari (macOS):** enable *Edit → Spelling and Grammar → Check Spelling While
   Typing* (and *Check Grammar With Spelling*). Repeat the same inputs. Safari
   uses the system dictionary/grammar checker; grammar behaviour is macOS-version
   dependent.
3. **Firefox:** enable *Settings → Language → Check your spelling as you type*.
   Repeat the same inputs; Firefox has no built-in grammar checker.
4. Confirm no field sends typing anywhere: the app adds no network calls for
   spelling/grammar. Browser-native services (if the user enabled them) remain
   governed by the browser's own privacy settings.
