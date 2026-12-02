import { authenticatedFetch } from '../../utils/api';
/**
 * OCR API Service
 *
 * API client for the OCR shard backend.
 */

import type {
  OCRResponse,
  OCRHealthResponse,
  OCREngine,
} from './types';

const API_PREFIX = '/api/ocr';

// Document info for selection
export interface DocumentInfo {
  id: string;
  name: string;
  file_type: string;
  page_count: number;
  created_at: string;
}

// Generic fetch wrapper with error handling
async function fetchAPI<T>(endpoint: string, options?: RequestInit): Promise<T> {
  const response = await authenticatedFetch(`${API_PREFIX}${endpoint}`, {
    headers: {
      'Content-Type': 'application/json',
      ...options?.headers,
    },
    ...options,
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: response.statusText }));
    throw new Error(error.detail || error.message || `HTTP ${response.status}`);
  }

  return response.json();
}

// ============================================
// Health Check
// ============================================

export async function getOCRHealth(): Promise<OCRHealthResponse> {
  return fetchAPI<OCRHealthResponse>('/health');
}

// ============================================
// OCR Operations
// ============================================

export async function ocrPage(data: {
  image_path: string;
  engine?: OCREngine;
  language?: string;
}): Promise<OCRResponse> {
  return fetchAPI<OCRResponse>('/page', {
    method: 'POST',
    body: JSON.stringify({
      image_path: data.image_path,
      engine: data.engine || 'tesseract',
      language: data.language || 'en',
    }),
  });
}

export async function ocrDocument(data: {
  document_id: string;
  engine?: OCREngine;
  language?: string;
}): Promise<OCRResponse> {
  return fetchAPI<OCRResponse>('/document', {
    method: 'POST',
    body: JSON.stringify({
      document_id: data.document_id,
      engine: data.engine || 'tesseract',
      language: data.language || 'en',
    }),
  });
}

export async function ocrUpload(
  file: File,
  engine: OCREngine = 'tesseract',
  language: string = 'en'
): Promise<OCRResponse> {
  const formData = new FormData();
  formData.append('file', file);

  const response = await authenticatedFetch(
    `${API_PREFIX}/upload?engine=${engine}&language=${language}`,
    {
      method: 'POST',
      body: formData,
    }
  );

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: response.statusText }));
    throw new Error(error.detail || error.message || `HTTP ${response.status}`);
  }

  return response.json();
}

// ============================================
// Document Operations
// ============================================

export async function getDocumentsForOCR(page: number, query: string, signal: AbortSignal) {
  const params = new URLSearchParams({ page: String(page), page_size: '20', ocr_only: 'true', q: query.trim() });
  const response = await authenticatedFetch(`/api/documents/items?${params}`, { signal });
  if (!response.ok) {
    throw new Error(`Failed to fetch documents (HTTP ${response.status})`);
  }

  type Row = Omit<DocumentInfo, 'name'> & { filename: string; title?: string };
  const data: { items: Row[]; page_size: number; total: number } = await response.json();
  return {
    pages: Math.max(1, Math.ceil(data.total / data.page_size)),
    items: data.items.map(doc => ({
      ...doc,
      name: doc.title && doc.title !== doc.filename ? `${doc.filename} (${doc.title})` : doc.filename,
      file_type: doc.file_type || doc.filename.split('.').pop() || 'unknown type',
    })),
  };
}
