import { createSignal, createEffect, createMemo, Show, For } from 'solid-js';
import { useSearchParams } from '@solidjs/router';
import { FileGrid } from './FileGrid';
import { UploadZone } from './UploadZone';
import { FileViewer } from './FileViewer';
import PageHeader from '../ui/PageHeader';
import { Modal } from '../ui/Modal';
import { Toast } from '../ui/Toast';
import { createFolder, indexFiles } from '../../services/api';
import type { BrowserFile } from '../../types';

interface SelectedFile {
  id: string | null;
  path: string;
}

export default function FilesPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [selected, setSelected] = createSignal<SelectedFile | null>(null);
  const [newFolderOpen, setNewFolderOpen] = createSignal(false);
  const [folderDraft, setFolderDraft] = createSignal('');
  const [isCreatingFolder, setIsCreatingFolder] = createSignal(false);
  const [isIndexing, setIsIndexing] = createSignal(false);
  const [toast, setToast] = createSignal<{ message: string; type: 'success' | 'error' } | null>(null);

  const showToast = (message: string, type: 'success' | 'error') => {
    setToast({ message, type });
    setTimeout(() => setToast(null), 4000);
  };

  const queryValue = (value: string | string[] | undefined) =>
    Array.isArray(value) ? value[0] : value;

  const currentPath = createMemo(() => {
    const raw = queryValue(searchParams.path as string | string[] | undefined) || '';
    return raw.replace(/^\/+|\/+$/g, '');
  });

  // Deep links: `/files?file=<frame_id>` opens a tracked file; `/files?path=…`
  // opens a folder; `/files?file_path=<relative path>` opens an untracked file.
  createEffect(() => {
    const file = queryValue(searchParams.file as string | string[] | undefined);
    const filePath = queryValue(searchParams.file_path as string | string[] | undefined);
    if (file) {
      setSelected({ id: String(file), path: filePath ? String(filePath) : '' });
    } else if (filePath) {
      setSelected({ id: null, path: String(filePath) });
    } else {
      setSelected(null);
    }
  });

  const navigateTo = (path: string) => {
    const normalized = path.replace(/^\/+|\/+$/g, '');
    setSelected(null);
    setSearchParams(
      {
        path: normalized || undefined,
        file: undefined,
        file_path: undefined,
      },
      { replace: true },
    );
  };

  const selectFile = (file: BrowserFile) => {
    const id = file.frame_id != null ? String(file.frame_id) : null;
    setSelected({ id, path: file.path });
    setSearchParams(
      {
        file: id ?? undefined,
        file_path: file.path,
      },
      { replace: true },
    );
  };

  const handlePathChange = (newPath: string) => {
    setSelected((prev) => (prev ? { ...prev, path: newPath } : { id: null, path: newPath }));
    setSearchParams({ file_path: newPath }, { replace: true });
  };

  const crumbs = createMemo(() => {
    const parts = currentPath().split('/').filter(Boolean);
    let acc = '';
    return parts.map((part) => {
      acc = acc ? `${acc}/${part}` : part;
      return { name: part, path: acc };
    });
  });

  const runIndex = async () => {
    if (isIndexing()) return;
    setIsIndexing(true);
    try {
      const report = await indexFiles();
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('files-changed'));
      }
      const parts = [
        `Indexed ${report.indexed_count} file${report.indexed_count === 1 ? '' : 's'}`,
      ];
      if (report.skipped_count) {
        parts.push(`${report.skipped_count} skipped`);
      }
      if (report.stale_count) {
        parts.push(`${report.stale_count} stale`);
      }
      if (report.budget_exhausted) {
        parts.push('more remain — run again to continue');
      }
      showToast(parts.join('; '), 'success');
    } catch (error) {
      showToast(error instanceof Error ? error.message : 'Failed to index files', 'error');
    } finally {
      setIsIndexing(false);
    }
  };

  const saveFolder = async () => {
    const name = folderDraft().trim();
    if (!name || isCreatingFolder()) return;
    if (name === '.' || name === '..' || name.includes('/') || name.includes('\\')) {
      showToast('Folder names cannot contain slashes', 'error');
      return;
    }
    const folderPath = currentPath() ? `${currentPath()}/${name}` : name;
    setIsCreatingFolder(true);
    try {
      await createFolder(folderPath);
      setNewFolderOpen(false);
      setFolderDraft('');
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('files-changed'));
      }
      showToast('Folder created', 'success');
    } catch (error) {
      showToast(error instanceof Error ? error.message : 'Failed to create folder', 'error');
    } finally {
      setIsCreatingFolder(false);
    }
  };

  return (
    <div class="files-page page-shell">
      <PageHeader title="Files" />

      <div class="files-toolbar">
        <nav class="files-breadcrumb" aria-label="Breadcrumb">
          <button
            type="button"
            class="crumb-button"
            aria-current={currentPath() === '' ? 'page' : undefined}
            onClick={() => navigateTo('')}
          >
            Files
          </button>
          <For each={crumbs()}>
            {(crumb) => (
              <>
                <span class="crumb-sep" aria-hidden="true">/</span>
                <button
                  type="button"
                  class="crumb-button"
                  aria-current={crumb.path === currentPath() ? 'page' : undefined}
                  onClick={() => navigateTo(crumb.path)}
                >
                  {crumb.name}
                </button>
              </>
            )}
          </For>
        </nav>
        <div class="files-toolbar-actions">
          <button
            type="button"
            class="btn-secondary index-now-button"
            onClick={() => void runIndex()}
            disabled={isIndexing()}
          >
            {isIndexing() ? 'Indexing…' : 'Index now'}
          </button>
          <button
            type="button"
            class="btn-secondary new-folder-button"
            onClick={() => {
              setFolderDraft('');
              setNewFolderOpen(true);
            }}
          >
            New folder
          </button>
        </div>
      </div>

      <div class="files-content">
        <div class="files-main">
          <section class="upload-section">
            <UploadZone path={currentPath()} />
          </section>

          <section class="files-grid-section">
            <FileGrid
              path={currentPath()}
              selectedFileId={selected()?.id ?? null}
              selectedFilePath={selected()?.path || null}
              onNavigate={navigateTo}
              onFileSelect={selectFile}
            />
          </section>
        </div>

        <aside class="file-viewer-panel">
          <FileViewer
            fileId={selected()?.id ?? null}
            filePath={selected()?.id ? null : selected()?.path || null}
            onPathChange={handlePathChange}
          />
        </aside>
      </div>

      <Modal
        isOpen={newFolderOpen()}
        onClose={() => setNewFolderOpen(false)}
        title="New folder"
        size="small"
      >
        <div class="modal-content">
          <label class="modal-field-label" for="new-folder-input">Folder name</label>
          <input
            id="new-folder-input"
            class="modal-field"
            spellcheck="false"
            value={folderDraft()}
            onInput={(e) => setFolderDraft(e.currentTarget.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') void saveFolder();
            }}
            placeholder="e.g. characters"
            autofocus
          />
          <p class="modal-hint">
            Creates a folder inside {currentPath() ? `/${currentPath()}` : 'the files root'}.
          </p>
          <div class="modal-actions">
            <button class="btn-secondary" onClick={() => setNewFolderOpen(false)}>
              Cancel
            </button>
            <button
              class="btn-primary"
              disabled={isCreatingFolder() || !folderDraft().trim()}
              onClick={() => void saveFolder()}
            >
              {isCreatingFolder() ? 'Creating…' : 'Create'}
            </button>
          </div>
        </div>
      </Modal>

      <Show when={toast()}>
        <Toast message={toast()!.message} type={toast()!.type} />
      </Show>
    </div>
  );
}
