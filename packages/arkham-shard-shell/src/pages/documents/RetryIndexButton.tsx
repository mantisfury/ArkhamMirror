import { useState } from 'react';
import { useToast } from '../../context/ToastContext';
import { authenticatedFetch } from '../../utils/api';

type IndexableDocument = {
  id: string;
  status: string;
  processing_error?: string | null;
  page_count: number;
  chunk_count: number;
};

export function RetryIndexButton({ doc, onRefresh }: {
  doc: IndexableDocument;
  onRefresh: () => void;
}) {
  const { toast } = useToast();
  const [indexing, setIndexing] = useState(false);
  if (doc.page_count === 0 || (
    doc.status !== 'failed' && doc.status !== 'processing' &&
    doc.chunk_count !== 0 && !doc.processing_error
  )) return null;

  async function retry() {
    setIndexing(true);
    try {
      const response = await authenticatedFetch(
        `/api/documents/items/${encodeURIComponent(doc.id)}/retry-index`,
        { method: 'POST' },
      );
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || 'Indexing failed');
      toast.success(`Saved ${result.chunks_saved} searchable passage(s).`);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Indexing failed');
    } finally {
      setIndexing(false);
      onRefresh();
    }
  }

  return (
    <button
      className="btn btn-secondary"
      type="button"
      disabled={indexing}
      onClick={event => { event.stopPropagation(); void retry(); }}
      title="Rebuild the search index from saved text. Keeps the original file."
    >
      {indexing ? 'Indexing...' : 'Retry indexing'}
    </button>
  );
}
