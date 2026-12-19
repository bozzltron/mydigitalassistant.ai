import { createSignal, Show, For, createEffect, onCleanup } from 'solid-js';
import {
  browseFiles,
  deleteFile,
  deletePath,
  rawFileDownloadUrl,
} from '../../services/api';
import { Toast } from '../ui/Toast';
import { Modal } from '../ui/Modal';
import { FileIcon, fileKind } from '../ui/Icons';
import type { BrowserFile, BrowserFolder } from '../../types';
import { htmlPreviewUrl, isHtmlFile } from '../../utils/filePreview';

type PendingDelete =
  | { kind: 'file'; file: BrowserFile }
  | { kind: 'folder'; folder: BrowserFolder; count: number | null };

const FolderIcon = () => (
  <span class="file-icon folder-icon" aria-hidden="true">
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
    </svg>
  </span>
);

export const FileGrid = (props: {
  /** Current sandbox-relative folder (empty string is the sandbox root). */
  path?: string;
  onNavigate?: (path: string) => void;
  onFileSelect?: (file: BrowserFile) => void;
  /** The file currently shown in the preview, highlighted in the list. */
  selectedFileId?: string | null;
  selectedFilePath?: string | null;
}) => {
  const [folders, setFolders] = createSignal<BrowserFolder[]>([]);
  const [files, setFiles] = createSignal<BrowserFile[]>([]);
  const [isLoading, setIsLoading] = createSignal(false);
  const [toast, setToast] = createSignal<{ message: string; type: 'success' | 'error' } | null>(null);
  const [pendingDelete, setPendingDelete] = createSignal<PendingDelete | null>(null);

  let loadSeq = 0;
  const showToast = (message: string, type: 'success' | 'error') => {
    setToast({ message, type });
    setTimeout(() => setToast(null), 4000);
  };

  const loadFolder = async () => {
    const seq = ++loadSeq;
    setIsLoading(true);
    try {
      const data = await browseFiles(props.path || '');
      if (seq !== loadSeq) return;
      setFolders(data.folders || []);
      setFiles(data.files || []);
    } catch (error) {
      if (seq !== loadSeq) return;
      console.error('Failed to load files:', error);
      setFolders([]);
      setFiles([]);
      showToast(error instanceof Error ? error.message : 'Failed to load files', 'error');
    } finally {
      if (seq === loadSeq) setIsLoading(false);
    }
  };

  createEffect(() => {
    // Reading props.path here makes navigation reload the folder.
    void (props.path || '');
    void loadFolder();
  });

  // Listen for file changes from tool calls (write_file, edit_file, delete_file, etc.)
  createEffect(() => {
    if (typeof window === 'undefined') return;
    const handleFilesChanged = () => void loadFolder();
    window.addEventListener('files-changed', handleFilesChanged);
    onCleanup(() => window.removeEventListener('files-changed', handleFilesChanged));
  });

  // Bring the selected row into view — a deep link can open a file partway
  // down a long folder. `nearest` does nothing if it is already visible.
  createEffect(() => {
    const id = props.selectedFileId;
    const filePath = props.selectedFilePath;
    if (!id && !filePath) return;
    for (const row of document.querySelectorAll<HTMLElement>('.file-item')) {
      if (
        (id && row.dataset.fileId === id) ||
        (filePath && row.dataset.filePath === filePath)
      ) {
        row.scrollIntoView?.({ block: 'nearest' });
        break;
      }
    }
  });

  const isSelected = (file: BrowserFile) => {
    if (props.selectedFileId && file.frame_id != null) {
      return String(file.frame_id) === String(props.selectedFileId);
    }
    return Boolean(props.selectedFilePath && file.path === props.selectedFilePath);
  };

  const confirmDelete = async () => {
    const pending = pendingDelete();
    if (!pending) return;
    setPendingDelete(null);
    try {
      if (pending.kind === 'file') {
        if (pending.file.frame_id != null) {
          await deleteFile(String(pending.file.frame_id));
        } else {
          await deletePath(pending.file.path);
        }
        showToast('File deleted', 'success');
      } else {
        await deletePath(pending.folder.path, true);
        showToast('Folder deleted', 'success');
      }
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('files-changed'));
      }
      await loadFolder();
    } catch (error) {
      console.error('Failed to delete:', error);
      showToast(error instanceof Error ? error.message : 'Failed to delete', 'error');
    }
  };

  const displayName = (file: BrowserFile) => file.file_name || file.name || file.path;

  // The browser renders PDFs natively; a click opens one in a new tab rather
  // than selecting it into the (text-only) viewer.
  const isPdf = (file: BrowserFile) => (file.file_ext || '').toLowerCase() === 'pdf';

  const isHtml = (file: BrowserFile) =>
    isHtmlFile(file.file_ext, file.file_name || file.name);

  const fileDownloadUrl = (file: BrowserFile) =>
    file.frame_id != null
      ? `/files/${file.frame_id}/download`
      : rawFileDownloadUrl(file.path);

  const pdfUrl = (file: BrowserFile) =>
    file.frame_id != null
      ? `/files/${file.frame_id}/download?inline=true`
      : rawFileDownloadUrl(file.path, true);

  const openFolderDelete = async (folder: BrowserFolder) => {
    let count: number | null = null;
    try {
      const data = await browseFiles(props.path || '', { includeCounts: true });
      const found = data.folders.find((entry) => entry.path === folder.path);
      if (typeof found?.file_count === 'number') count = found.file_count;
    } catch {
      // The count is advisory; the confirmation still protects the delete.
    }
    setPendingDelete({ kind: 'folder', folder, count });
  };

  const pendingFolder = () => {
    const pending = pendingDelete();
    return pending?.kind === 'folder' ? pending : null;
  };

  const pendingFileName = () => {
    const pending = pendingDelete();
    return pending?.kind === 'file' ? displayName(pending.file) : '';
  };

  const formatFileSize = (bytes: number | null | undefined) => {
    // A missing size reads as "—", never "NaN MB".
    if (bytes == null || Number.isNaN(bytes)) return '—';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1048576).toFixed(1)} MB`;
  };

  const formatDate = (value: number | null | undefined) => {
    if (value == null || Number.isNaN(value)) return '—';
    try {
      // Filesystem mtime is seconds; frame timestamps are strings elsewhere.
      const date = new Date(value > 1e12 ? value : value * 1000);
      return date.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' });
    } catch {
      return '—';
    }
  };

  return (
    <div class="file-grid">
      <div class="file-grid-header">
        <h3>{props.path ? `/${props.path}` : 'Files'}</h3>
        <button class="btn-secondary" onClick={() => void loadFolder()} disabled={isLoading()}>
          {isLoading() ? 'Refreshing...' : 'Refresh'}
        </button>
      </div>

      <Show when={isLoading()}>
        <div class="loading">Loading files...</div>
      </Show>

      <Show when={!isLoading() && (folders().length > 0 || files().length > 0)}>
        <div class="files-container">
          <div class="files-table-header">
            <span>Name</span>
            <span>Size</span>
            <span>Updated</span>
            <span>Actions</span>
          </div>
          <div class="files-list">
            <For each={folders()}>{folder => (
              <div
                class="file-item folder-item"
                data-folder-path={folder.path}
                onClick={() => props.onNavigate?.(folder.path)}
              >
                <div class="file-cell file-name-cell">
                  <FolderIcon />
                  <span class="file-name" title={folder.path}>{folder.name}</span>
                </div>
                <div class="file-cell file-size-cell">
                  <span class="file-size">—</span>
                </div>
                <div class="file-cell file-date-cell">
                  <span class="file-date">{formatDate(folder.modified)}</span>
                </div>
                <div class="file-cell file-actions-cell">
                  <button
                    class="btn-secondary danger"
                    onClick={(e) => { e.stopPropagation(); void openFolderDelete(folder); }}
                  >
                    Delete
                  </button>
                </div>
              </div>
            )}</For>
            <For each={files()}>{file => (
              <div
                class={`file-item${isSelected(file) ? ' is-selected' : ''}`}
                data-file-id={file.frame_id != null ? String(file.frame_id) : undefined}
                data-file-path={file.path}
                aria-current={isSelected(file) ? 'true' : undefined}
                onClick={() => {
                  if (isPdf(file)) {
                    window.open(pdfUrl(file), '_blank', 'noopener');
                  } else {
                    props.onFileSelect?.(file);
                  }
                }}
              >
                <div class="file-cell file-name-cell">
                  <span class="file-icon"><FileIcon kind={fileKind(file.file_ext || file.source_type || '')} /></span>
                  <span class="file-name" title={file.path}>{displayName(file)}</span>
                </div>
                <div class="file-cell file-size-cell">
                  <span class="file-size">{formatFileSize(file.file_size)}</span>
                </div>
                <div class="file-cell file-date-cell">
                  <span class="file-date">{formatDate(file.modified)}</span>
                </div>
                <div class="file-cell file-actions-cell">
                  <Show when={isHtml(file)}>
                    <a
                      class="btn-secondary file-open-browser"
                      href={htmlPreviewUrl(file.frame_id, file.path)}
                      target="_blank"
                      rel="noopener noreferrer"
                      title="Open in browser tab"
                      onClick={(e) => e.stopPropagation()}
                    >
                      Open tab
                    </a>
                  </Show>
                  <a
                    class="btn-secondary file-download"
                    href={fileDownloadUrl(file)}
                    download={displayName(file)}
                    onClick={(e) => e.stopPropagation()}
                  >
                    Download
                  </a>
                  <button
                    class="btn-secondary danger"
                    onClick={(e) => { e.stopPropagation(); setPendingDelete({ kind: 'file', file }); }}
                  >
                    Delete
                  </button>
                </div>
              </div>
            )}</For>
          </div>
        </div>
      </Show>

      <Show when={!isLoading() && folders().length === 0 && files().length === 0}>
        <div class="empty-state">
          <p>This folder is empty</p>
          <p class="empty-hint">Upload a file above or create a folder to get started</p>
        </div>
      </Show>

      <Modal
        isOpen={!!pendingDelete()}
        onClose={() => setPendingDelete(null)}
        title={pendingFolder() ? 'Delete folder' : 'Delete file'}
        size="small"
      >
        <div class="modal-content">
          <Show
            when={pendingFolder()}
            fallback={
              <p>
                Delete <strong>{pendingFileName()}</strong>?
                {' '}This removes the file and its memory, and cannot be undone.
              </p>
            }
          >
            {(pending) => (
              <p>
                Delete <strong>{pending().folder.name}</strong>?
                {' '}
                {pending().count != null
                  ? `It contains ${pending().count} file${pending().count === 1 ? '' : 's'}, and everything inside will be deleted.`
                  : 'Everything inside will be deleted.'}
                {' '}This cannot be undone.
              </p>
            )}
          </Show>
          <div class="modal-actions">
            <button class="btn-secondary" onClick={() => setPendingDelete(null)}>Cancel</button>
            <button
              class="btn-primary danger"
              onClick={() => void confirmDelete()}
            >
              Delete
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
