import { createSignal, Show, For } from 'solid-js';
import { postFileUpload } from '../../services/api';
import { ACCEPT_ATTR, isSupportedUploadExt } from '../../utils/uploadFormats';
import { Toast } from '../ui/Toast';

interface UploadedFile {
  id: number;
  name: string;
  size: number;
  status: 'uploading' | 'completed' | 'error';
  error?: string;
}

export const UploadZone = (props: { path?: string } = {}) => {
  const [files, setFiles] = createSignal<UploadedFile[]>([]);
  const [isDragging, setIsDragging] = createSignal(false);
  const [toast, setToast] = createSignal<{ message: string; type: 'success' | 'error' } | null>(null);

  const showToast = (message: string, type: 'success' | 'error') => {
    setToast({ message, type });
    setTimeout(() => setToast(null), 4000);
  };

  const handleDragOver = (e: Event) => {
    e.preventDefault();
    setIsDragging(true);
  };

  const handleDragLeave = () => {
    setIsDragging(false);
  };

  const handleDrop = (e: Event) => {
    e.preventDefault();
    setIsDragging(false);

    if (e instanceof DragEvent && e.dataTransfer?.files) {
      const droppedFiles = Array.from(e.dataTransfer.files);
      processFiles(droppedFiles);
    }
  };

  const handleFileInput = (e: Event) => {
    if (e.target instanceof HTMLInputElement && e.target.files) {
      const selectedFiles = Array.from(e.target.files);
      processFiles(selectedFiles);
    }
  };

  const processFiles = async (fileList: File[]) => {
    for (const file of fileList) {
      // `accept` filters the file picker but not a drag-and-drop, so an
      // unsupported file could still reach the backend and come back as a
      // generic 400. Reject it here with a message that says why.
      const ext = file.name.split('.').pop()?.toLowerCase() ?? ''
      if (!isSupportedUploadExt(ext)) {
        showToast(
          `Can't read .${ext || file.name} — try PDF, Word, Excel, PowerPoint, OpenDocument, text, or PNG/JPEG/WebP images`,
          'error',
        )
        continue
      }

      const fileId = Date.now() + Math.random();
      const newFile: UploadedFile = {
        id: fileId,
        name: file.name,
        size: file.size,
        status: 'uploading'
      };

      setFiles(prev => [...prev, newFile]);

      try {
        await postFileUpload(file, props.path || '');
        setFiles(prev =>
          prev.map(f =>
            f.id === fileId ? { ...f, status: 'completed' } : f
          )
        );
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('files-changed'));
        }
        showToast(`Uploaded: ${file.name}`, 'success');
      } catch (error) {
        const errorMsg = error instanceof Error ? error.message : 'Upload failed';
        setFiles(prev =>
          prev.map(f =>
            f.id === fileId ? { ...f, status: 'error', error: errorMsg } : f
          )
        );
        showToast(`Failed: ${file.name} - ${errorMsg}`, 'error');
      }
    }
  };

  const formatFileSize = (bytes: number) => {
    if (bytes < 1024) return bytes + ' B';
    else if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
    else return (bytes / 1048576).toFixed(1) + ' MB';
  };

  const targetLabel = () => (props.path ? `/${props.path}` : 'the files root');
  return (
    <div class="upload-zone">
      <h3>Upload Files</h3>
      <p class="upload-target">Uploads go to {targetLabel()}</p>

      <div
        class={`drop-area ${isDragging() ? 'dragging' : ''}`}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
      >
        <p>Drag & drop files here or click to browse</p>
        <input
          type="file"
          multiple
          onChange={handleFileInput}
          class="file-input"
          accept={ACCEPT_ATTR}
        />
      </div>

      <div class="uploaded-files">
        <Show when={files().length > 0}>
          <ul>
            <For each={files()}>{file => (
              <li class="file-item">
                <span class="file-name">{file.name}</span>
                <span class="file-size">{formatFileSize(file.size)}</span>
                <span class={`file-status ${file.status}`}>
                  {file.status === 'uploading' ? 'Uploading...' :
                   file.status === 'completed' ? 'Uploaded' :
                   file.error ? `Error: ${file.error}` : 'Error'}
                </span>
              </li>
            )}</For>
          </ul>
        </Show>
      </div>

      <Show when={toast()}>
        <Toast message={toast()!.message} type={toast()!.type} />
      </Show>
    </div>
  );
};