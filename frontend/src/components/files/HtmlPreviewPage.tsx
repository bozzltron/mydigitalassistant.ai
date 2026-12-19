import { createEffect, createMemo, createSignal, Show } from 'solid-js';
import { useSearchParams } from '@solidjs/router';
import { api, readRawFile } from '../../services/api';
import { sandboxedHtml } from '../../utils/htmlPreview';
import { isHtmlFile } from '../../utils/filePreview';

interface HtmlContent {
  content: string;
  file_name?: string | null;
  file_ext?: string | null;
  path?: string | null;
  name?: string;
}

const queryValue = (value: string | string[] | undefined) =>
  Array.isArray(value) ? value[0] : value;

export default function HtmlPreviewPage() {
  const [searchParams] = useSearchParams();
  const [content, setContent] = createSignal('');
  const [displayName, setDisplayName] = createSignal('');
  const [filePath, setFilePath] = createSignal('');
  const [error, setError] = createSignal<string | null>(null);
  const [loading, setLoading] = createSignal(true);
  let loadSeq = 0;

  const fileId = () => queryValue(searchParams.file as string | string[] | undefined);
  const pathParam = () =>
    queryValue(searchParams.path as string | string[] | undefined) ||
    queryValue(searchParams.file_path as string | string[] | undefined);

  const load = async () => {
    const seq = ++loadSeq;
    const id = fileId();
    const path = pathParam();
    setLoading(true);
    setError(null);
    setContent('');
    try {
      if (!id && !path) {
        throw new Error('No file specified.');
      }
      let data: HtmlContent;
      if (id) {
        data = await api<HtmlContent>(`/files/${encodeURIComponent(id)}/content`);
      } else {
        data = await readRawFile(path!);
      }
      if (seq !== loadSeq) return;
      const name = data.file_name || data.name || (data.path || path || '').split('/').pop() || 'HTML preview';
      const ext = data.file_ext || (name.includes('.') ? name.split('.').pop() : '');
      if (!isHtmlFile(ext, name)) {
        throw new Error('Only HTML files can be opened in a browser tab.');
      }
      setDisplayName(name);
      setFilePath(data.path || path || '');
      setContent(data.content || '');
    } catch (err) {
      if (seq !== loadSeq) return;
      setError(err instanceof Error ? err.message : 'Failed to load HTML file');
    } finally {
      if (seq === loadSeq) setLoading(false);
    }
  };

  createEffect(() => {
    void fileId();
    void pathParam();
    void load();
  });

  const htmlDoc = createMemo(() => sandboxedHtml(content()));
  const folder = createMemo(() => {
    const path = filePath();
    return path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '';
  });
  const filesHref = createMemo(() => {
    if (fileId()) {
      return `/files?file=${encodeURIComponent(fileId()!)}`;
    }
    return folder() ? `/files?path=${encodeURIComponent(folder())}` : '/files';
  });

  return (
    <div class="html-preview-page">
      <header class="html-preview-header">
        <h1>{displayName() || 'HTML preview'}</h1>
        <a class="btn-secondary" href={filesHref()}>
          Back to Files
        </a>
      </header>

      <Show when={loading()}>
        <div class="html-preview-state">Loading HTML...</div>
      </Show>

      <Show when={!loading() && error()}>
        <div class="html-preview-state error-state">
          <p>Could not open HTML file</p>
          <p class="error-hint">{error()}</p>
        </div>
      </Show>

      <Show when={!loading() && !error() && content() !== null}>
        <iframe
          class="html-preview-frame"
          title={displayName() || 'HTML preview'}
          sandbox="allow-scripts"
          srcdoc={htmlDoc()}
        />
      </Show>
    </div>
  );
}
