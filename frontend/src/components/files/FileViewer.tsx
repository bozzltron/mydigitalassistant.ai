import { createSignal, Show, createMemo, createEffect } from 'solid-js';
import {
  api,
  movePath,
  rawFileDownloadUrl,
  readRawFile,
  renameFile,
  saveFileContent,
} from '../../services/api';
import DOMPurify from 'dompurify';
import { renderMarkdown } from '../../utils/markdown';
import { sandboxedHtml } from '../../utils/htmlPreview';
import { htmlPreviewUrl, isHtmlFile } from '../../utils/filePreview';
import { Toast } from '../ui/Toast';
import { Modal } from '../ui/Modal';
import { FileIcon, fileKind } from '../ui/Icons';

interface FileContentResponse {
  frame_id: number;
  frame_name: string;
  path?: string | null;
  content: string;
  content_format?: string;
  file_name: string | null;
  file_ext: string | null;
  file_size: number | null;
}

// Extensions whose bytes are readable text. Anything else is treated as binary:
// the content route decodes with errors="replace", so a PDF or .docx rendered as
// text is noise, not a preview.
const TEXT_EXTS = new Set([
  'txt', 'csv', 'tsv', 'json', 'geojson', 'xml', 'html', 'htm', 'yaml', 'yml', 'toml',
  'ini', 'cfg', 'conf', 'log', 'eml', 'ics', 'srt', 'vtt',
  'py', 'js', 'jsx', 'ts', 'tsx', 'css', 'scss', 'sh', 'bash', 'zsh',
  'sql', 'rs', 'go', 'java', 'c', 'h', 'cpp', 'hpp', 'rb', 'php', 'swift', 'kt',
]);

const MARKDOWN_EXTS = new Set(['md', 'markdown']);
// Rendered rather than shown as source. Kept out of TEXT_EXTS' render branch so
// a .html file gets a real preview instead of a wall of markup.
const HTML_EXTS = new Set(['html']);

export const FileViewer = (props: {
  fileId?: string | null;
  /** Sandbox-relative path for an untracked file (no frame id yet). */
  filePath?: string | null;
  onPathChange?: (path: string) => void;
}) => {
  const [fileData, setFileData] = createSignal<FileContentResponse | null>(null);
  const [isLoading, setIsLoading] = createSignal(false);
  const [toast, setToast] = createSignal<{ message: string; type: 'success' | 'error' } | null>(null);

  const showToast = (message: string, type: 'success' | 'error') => {
    setToast({ message, type });
    setTimeout(() => setToast(null), 4000);
  };

  const loadFile = async (overridePath?: string) => {
    const fileId = props.fileId;
    const path = overridePath ?? props.filePath;
    if (!fileId && !path) {
      setFileData(null);
      return;
    }

    setIsLoading(true);
    try {
      const data = fileId
        ? await api<FileContentResponse>(`/files/${fileId}/content`)
        : await readRawFile(path!).then((raw) => ({
            frame_id: raw.frame_id ?? 0,
            frame_name: raw.name,
            path: raw.path,
            content: raw.content,
            content_format: raw.content_format,
            file_name: raw.file_name ?? raw.name,
            file_ext: raw.file_ext,
            file_size: raw.file_size,
          }));
      setFileData(data);
    } catch (error) {
      console.error('Failed to load file:', error);
      showToast('Failed to load file content', 'error');
      setFileData(null);
    } finally {
      setIsLoading(false);
    }
  };

  createEffect(() => {
    const fileId = props.fileId;
    const path = props.filePath;
    if (fileId || path) {
      void loadFile();
    } else {
      setFileData(null);
    }
  });

  const ext = createMemo(() => (fileData()?.file_ext || '').toLowerCase());
  const isMarkdown = createMemo(() => MARKDOWN_EXTS.has(ext()));
  const isHtml = createMemo(() => HTML_EXTS.has(ext()));
  const isText = createMemo(() => TEXT_EXTS.has(ext()) && !isHtml());
  const isDocx = createMemo(() => ext() === 'docx');
  // The server renders a .docx to escaped HTML (content_format === 'html');
  // sanitize before it reaches innerHTML as a second line of defence.
  const docxHtml = createMemo(() => DOMPurify.sanitize(fileData()?.content || ''));
  // The browser renders PDFs natively, so a PDF opens in a tab instead of
  // showing "no preview".
  const isPdf = createMemo(() => ext() === 'pdf');

  const filePathDisplay = createMemo(() => fileData()?.path || props.filePath || '');
  const displayName = createMemo(() => {
    const name = fileData()?.file_name || fileData()?.frame_name || '';
    return name.replace(/\\/g, '/').split('/').filter(Boolean).pop() || name;
  });
  // The rename modal edits the base name only; the folder and extension are
  // fixed (the backend refuses an extension change, and the browser keeps the
  // folder by sending a bare basename).
  const baseName = createMemo(() => {
    const name = displayName();
    const e = ext();
    return e && name.toLowerCase().endsWith(`.${e}`)
      ? name.slice(0, -(e.length + 1))
      : name;
  });

  const [renameOpen, setRenameOpen] = createSignal(false);
  const [renameDraft, setRenameDraft] = createSignal('');
  const [isRenaming, setIsRenaming] = createSignal(false);

  // In-place editing: text files only (a textarea cannot round-trip binary bytes,
  // and the backend refuses them with 415 anyway).
  const canEdit = createMemo(
    () => Boolean(props.fileId) && (isText() || isMarkdown() || isHtml()),
  );
  const [isEditing, setIsEditing] = createSignal(false);
  const [editDraft, setEditDraft] = createSignal('');
  const [isSavingEdit, setIsSavingEdit] = createSignal(false);

  const startEdit = () => {
    setEditDraft(fileData()?.content ?? '');
    setIsEditing(true);
  };

  const saveEdit = async () => {
    const fileId = props.fileId;
    if (!fileId) return;
    setIsSavingEdit(true);
    try {
      await saveFileContent(fileId, editDraft());
      setIsEditing(false);
      await loadFile();
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('files-changed'));
      }
      showToast('File saved', 'success');
    } catch (error) {
      showToast(
        error instanceof Error ? error.message : 'Failed to save file',
        'error'
      );
    } finally {
      setIsSavingEdit(false);
    }
  };

  const copyName = async () => {
    try {
      await navigator.clipboard.writeText(displayName());
      showToast('File name copied', 'success');
    } catch {
      showToast('Could not copy the file name', 'error');
    }
  };

  /**
   * Print the document in view, not the app.
   *
   * Text/markdown/HTML go through the `@media print` rules scoped by the
   * `printing-document` class. A PDF is handed to the browser's own viewer,
   * which owns the print dialog for it.
   */
  const downloadHref = () => {
    if (props.fileId) return `/files/${props.fileId}/download`;
    const path = fileData()?.path || props.filePath || '';
    return path ? rawFileDownloadUrl(path) : '#';
  };

  const openInlinePdf = () => {
    if (props.fileId) {
      window.open(`/files/${props.fileId}/download?inline=true`, '_blank', 'noopener');
    } else if (fileData()?.path || props.filePath) {
      window.open(
        rawFileDownloadUrl((fileData()?.path || props.filePath)!),
        '_blank',
        'noopener',
      );
    }
  };

  const printDocument = () => {
    if (isPdf()) {
      openInlinePdf();
      return;
    }
    const root = document.documentElement;
    root.classList.add('printing-document');
    const cleanup = () => {
      root.classList.remove('printing-document');
      window.removeEventListener('afterprint', cleanup);
    };
    window.addEventListener('afterprint', cleanup);
    window.print();
  };

  const openRename = () => {
    setRenameDraft(baseName());
    setRenameOpen(true);
  };

  const saveRename = async () => {
    const fileId = props.fileId;
    const draft = renameDraft().trim();
    if ((!fileId && !props.filePath) || !draft) return;
    setIsRenaming(true);
    try {
      if (fileId) {
        await renameFile(fileId, `${draft}.${ext()}`);
        setRenameOpen(false);
        // The frame id is unchanged by a rename, so reload by id to pick up the
        // new name, and let the grid refresh.
        await loadFile();
      } else {
        const current = fileData()?.path || props.filePath || '';
        const dir = current.includes('/') ? current.slice(0, current.lastIndexOf('/')) : '';
        const next = `${dir ? `${dir}/` : ''}${draft}.${ext()}`;
        await movePath(current, next);
        setRenameOpen(false);
        props.onPathChange?.(next);
        await loadFile(next);
      }
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('files-changed'));
      }
      showToast('File renamed', 'success');
    } catch (error) {
      showToast(
        error instanceof Error ? error.message : 'Failed to rename file',
        'error'
      );
    } finally {
      setIsRenaming(false);
    }
  };
  // Sanitized before it touches innerHTML, by the shared renderer.
  const markdownHtml = createMemo(() => renderMarkdown(fileData()?.content || ''));
  // Not sanitized, and not in the app's document at all: the iframe's opaque
  // origin is what makes agent-authored HTML safe to preview.
  const htmlDoc = createMemo(() => sandboxedHtml(fileData()?.content || ''));

  const formatFileSize = (bytes: number | null | undefined) => {
    if (!bytes) return 'Unknown';
    if (bytes < 1024) return bytes + ' B';
    else if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
    else return (bytes / 1048576).toFixed(1) + ' MB';
  };

  return (
    <div class="file-viewer">
      <Show when={isLoading()}>
        <div class="loading">Loading file...</div>
      </Show>

      <Show when={!isLoading() && fileData()}>
        <div class="file-content">
          <div class="file-header">
            <span class="file-icon-large"><FileIcon kind={fileKind(fileData()?.file_ext)} size={24} /></span>
            <div class="file-meta-info">
              <h3>{displayName() || fileData()?.frame_name}</h3>
              <Show when={filePathDisplay()}>
                <div class="file-path" title={filePathDisplay()}>/{filePathDisplay()}</div>
              </Show>
              <div class="file-details">
                <span class="file-ext">{fileData()?.file_ext?.toUpperCase() || 'FILE'}</span>
                <span class="file-size">{formatFileSize(fileData()?.file_size)}</span>
              </div>
            </div>
            <div class="file-viewer-actions">
              <Show when={canEdit() && !isEditing()}>
                <button class="btn-secondary" onClick={startEdit}>Edit</button>
              </Show>
              <Show when={isMarkdown() || isText() || isHtml() || isDocx() || isPdf()}>
                <button class="btn-secondary" onClick={printDocument}>Print</button>
              </Show>
              <Show when={isHtmlFile(ext(), displayName())}>
                <a
                  class="btn-secondary file-open-browser"
                  href={htmlPreviewUrl(
                    props.fileId ?? null,
                    fileData()?.path || props.filePath || null,
                  )}
                  target="_blank"
                  rel="noopener noreferrer"
                  title="Open in browser tab"
                >
                  Open in browser
                </a>
              </Show>
              <button class="btn-secondary" onClick={copyName}>Copy name</button>
              <button class="btn-secondary" onClick={openRename}>Rename</button>
              <a
                class="btn-secondary file-download"
                href={downloadHref()}
                download=""
              >
                Download
              </a>
            </div>
          </div>

          <Show when={isEditing()}>
            <textarea
              class="file-edit-textarea"
              value={editDraft()}
              onInput={(e) => setEditDraft(e.currentTarget.value)}
              spellcheck="false"
            />
            <div class="file-edit-actions">
              <button class="btn-secondary" onClick={() => setIsEditing(false)}>
                Cancel
              </button>
              <button
                class="btn-primary"
                onClick={() => void saveEdit()}
                disabled={isSavingEdit()}
              >
                {isSavingEdit() ? 'Saving…' : 'Save'}
              </button>
            </div>
          </Show>

          {/* Agent-authored HTML is previewed in a sandboxed iframe, never as
              sanitized innerHTML: allow-scripts for interactive reports, and
              never allow-same-origin — that would hand the document this app's
              origin and its unauthenticated memory API. */}
          <Show when={!isEditing()}>
            <Show
              when={!isHtml()}
              fallback={
                <iframe
                  class="file-content-html"
                  title={displayName() || 'HTML preview'}
                  sandbox="allow-scripts"
                  srcdoc={htmlDoc()}
                />
              }
            >
              <Show when={isMarkdown()}>
                {/* eslint-disable-next-line solid/no-innerhtml -- sanitized by DOMPurify */}
                <div class="file-content-markdown" innerHTML={markdownHtml()} />
              </Show>
              <Show when={!isMarkdown() && isText()}>
                <pre class="file-content-text">{fileData()?.content || '(empty file)'}</pre>
              </Show>
              <Show when={isDocx() && fileData()?.content_format === 'html'}>
                {/* eslint-disable-next-line solid/no-innerhtml -- server-generated and DOMPurify-sanitized */}
                <div class="file-content-docx" innerHTML={docxHtml()} />
              </Show>
              <Show when={!isMarkdown() && !isText() && (!isDocx() || fileData()?.content_format !== 'html')}>
                <Show
                  when={isPdf()}
                  fallback={
                    <div class="file-no-preview">
                      <p>No preview for this file type</p>
                      <p class="file-no-preview-hint">Download it to open it in the right app.</p>
                    </div>
                  }
                >
                  <div class="file-no-preview">
                    <p>PDF document</p>
                    <p class="file-no-preview-hint">The browser renders PDFs natively.</p>
                    <a
                      class="btn-primary"
                      href={props.fileId ? `/files/${props.fileId}/download?inline=true` : rawFileDownloadUrl(fileData()?.path || props.filePath || '', true)}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      Open in new tab
                    </a>
                  </div>
                </Show>
              </Show>
            </Show>
          </Show>
        </div>
      </Show>

      <Show when={!isLoading() && !fileData() && props.fileId}>
        <div class="error-state">
          <p>Failed to load file content</p>
          <p class="error-hint">The file may have been deleted or is inaccessible</p>
        </div>
      </Show>

      <Show when={!isLoading() && !fileData() && !props.fileId}>
        <div class="empty-state">
          <p>Select a file to view its content</p>
        </div>
      </Show>

      <Modal
        isOpen={renameOpen()}
        onClose={() => setRenameOpen(false)}
        title="Rename file"
        size="small"
      >
        <div class="modal-content">
          <label class="modal-field-label" for="rename-input">File name</label>
          <div class="rename-row">
            <input
              id="rename-input"
              class="modal-field"
              spellcheck="false"
              value={renameDraft()}
              onInput={(e) => setRenameDraft(e.currentTarget.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void saveRename()
              }}
              autofocus
            />
            <span class="rename-ext">.{ext()}</span>
          </div>
          <p class="modal-hint">
            The folder and extension are kept. Renaming updates the file's memory
            so the agent knows it by the new name.
          </p>
          <div class="modal-actions">
            <button class="btn-secondary" onClick={() => setRenameOpen(false)}>
              Cancel
            </button>
            <button
              class="btn-primary"
              onClick={() => void saveRename()}
              disabled={isRenaming() || !renameDraft().trim()}
            >
              {isRenaming() ? 'Saving…' : 'Save'}
            </button>
          </div>
        </div>
      </Modal>

      <Show when={toast()}>
        <Toast message={toast()!.message} type={toast()!.type} />
      </Show>
    </div>
  );
};
