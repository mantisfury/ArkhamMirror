/**
 * SearchPage - Main search interface
 *
 * Provides search input, filters, mode selection, and results display.
 */

import { useState, useEffect } from 'react';
import { useSearchParams, useNavigate } from 'react-router-dom';
import { Icon } from '../../components/common/Icon';
import { AIAnalystButton } from '../../components/AIAnalyst';
import { useProject } from '../../context/ProjectContext';
import { useToast } from '../../context/ToastContext';
import { SearchResultCard } from './SearchResultCard';
import { RAGChatPanel } from './RAGChatPanel';
import RegexSearchPanel from './RegexSearchPanel';
import { useSearch, findSimilar } from './api';
import type { SearchMode, SearchFilters, SearchResultItem, RegexMatch } from './types';

export function SearchPage() {
  const { activeProjectId } = useProject();
  return <ProjectSearch key={activeProjectId || 'global'} />;
}

function ProjectSearch() {
  const { toast } = useToast();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  // Search state from URL
  const queryFromUrl = searchParams.get('q') || '';
  const modeFromUrl = (searchParams.get('mode') || 'hybrid') as SearchMode;
  const similarDocId = searchParams.get('similar') || '';

  // Local state
  const [query, setQuery] = useState(queryFromUrl);
  const [searchMode, setSearchMode] = useState<SearchMode>(modeFromUrl);
  const [showFilters, setShowFilters] = useState(false);
  const [filters, setFilters] = useState<SearchFilters>({});
  const [similarResults, setSimilarResults] = useState<SearchResultItem[] | null>(null);
  const [similarLoading, setSimilarLoading] = useState(false);
  const [showRAGChat, setShowRAGChat] = useState(false);
  const [ragInitialQuestion, setRagInitialQuestion] = useState<string | undefined>();

  const [offset, setOffset] = useState(0);
  useEffect(() => setOffset(0), [queryFromUrl, searchMode, filters]);

  // Execute search when URL changes
  const { data, loading, error } = useSearch({
    query: queryFromUrl,
    request: {
      mode: searchMode,
      filters,
      limit: 20,
      offset,
    },
    enabled: !!queryFromUrl && searchMode !== 'regex',
  });

  // Update URL when search is executed
  const executeSearch = () => {
    if (!query.trim()) {
      toast.warning('Please enter a search query');
      return;
    }

    const params = new URLSearchParams();
    params.set('q', query);
    params.set('mode', searchMode);
    setSearchParams(params);
  };

  // Handle enter key in search input
  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter') {
      executeSearch();
    }
  };

  // Update filter state
  const updateFilter = (key: keyof SearchFilters, value: unknown) => {
    setFilters(prev => ({
      ...prev,
      [key]: value,
    }));
  };

  // Clear all filters
  const clearFilters = () => {
    setFilters({});
  };

  // Handle view document - navigate to document detail page
  const handleViewDocument = (docId: string) => {
    navigate(`/documents/${docId}`);
  };

  // Handle find similar - call the similar API
  const handleFindSimilar = async (docId: string) => {
    setSimilarLoading(true);
    setSimilarResults(null);

    // Update URL to show similar mode
    const params = new URLSearchParams();
    params.set('similar', docId);
    setSearchParams(params);

    try {
      const response = await findSimilar(docId, 10, 0.3);
      if (response.warning) toast.warning(response.warning);
      setSimilarResults(response.similar);
      if (response.similar.length === 0) {
        toast.info('No similar documents found. Try embedding your documents first.');
      }
    } catch (err) {
      toast.error('Failed to find similar documents');
      setSimilarResults([]);
    } finally {
      setSimilarLoading(false);
    }
  };

  // Handle ask about - open RAG chat with document context
  const handleAskAbout = (result: SearchResultItem) => {
    const question = `Tell me about the document "${result.title}". What are the main topics and key information it contains?`;
    setRagInitialQuestion(question);
    setShowRAGChat(true);
  };

  // Handle similar search from URL on page load
  useEffect(() => {
    if (similarDocId && !similarResults && !similarLoading) {
      handleFindSimilar(similarDocId);
    }
  }, [similarDocId]);

  // Show error toast if search fails
  useEffect(() => {
    if (error) {
      toast.error(`Search failed: ${error.message}`);
    }
  }, [error, toast]);

  return (
    <div className="search-page">
      <header className="page-header">
        <div className="page-title">
          <Icon name="Search" size={28} />
          <div>
            <h1>Search</h1>
            <p className="page-description">
              Hybrid semantic and keyword search across documents
            </p>
          </div>
        </div>
        <div className="page-actions">
          <button
            className={`btn btn-secondary ${showRAGChat ? 'active' : ''}`}
            onClick={() => setShowRAGChat(!showRAGChat)}
          >
            <Icon name="MessageSquare" size={16} />
            Ask AI
          </button>
          <AIAnalystButton
            shard="search"
            targetId={queryFromUrl || 'overview'}
            context={{
              query: queryFromUrl,
              mode: searchMode,
              filters: filters,
              resultsCount: data?.total || 0,
              results: data?.items?.slice(0, 5) || [],
            }}
            label="AI Analysis"
            disabled={false}
          />
        </div>
      </header>

      {/* Search Input Section */}
      <section className="search-input-section">
        <div className="search-input-wrapper">
          <Icon name="Search" size={20} className="search-input-icon" />
          <input
            type="text"
            className="search-input"
            placeholder="Search documents, entities, and content..."
            value={query}
            onChange={e => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
            autoFocus
          />
          {query && (
            <button
              className="clear-search-button"
              onClick={() => setQuery('')}
              title="Clear search"
            >
              <Icon name="X" size={16} />
            </button>
          )}
          <button className="search-submit-button" onClick={executeSearch}>
            <Icon name="ArrowRight" size={18} />
            Search
          </button>
        </div>

        {/* Search Mode Toggle */}
        <div className="search-mode-toggle">
          <button
            className={`mode-button ${searchMode === 'hybrid' ? 'active' : ''}`}
            onClick={() => setSearchMode('hybrid')}
          >
            <Icon name="Sparkles" size={16} />
            Hybrid
          </button>
          <button
            className={`mode-button ${searchMode === 'semantic' ? 'active' : ''}`}
            onClick={() => setSearchMode('semantic')}
          >
            <Icon name="Brain" size={16} />
            Semantic
          </button>
          <button
            className={`mode-button ${searchMode === 'keyword' ? 'active' : ''}`}
            onClick={() => setSearchMode('keyword')}
          >
            <Icon name="Type" size={16} />
            Keyword
          </button>
          <button
            className={`mode-button ${searchMode === 'regex' ? 'active' : ''}`}
            onClick={() => setSearchMode('regex')}
          >
            <Icon name="Regex" size={16} />
            Regex
          </button>
        </div>

        {/* Filters Toggle */}
        <button
          className="filters-toggle-button"
          onClick={() => setShowFilters(!showFilters)}
        >
          <Icon name="Filter" size={16} />
          Filters
          {Object.keys(filters).length > 0 && (
            <span className="filter-count-badge">{Object.keys(filters).length}</span>
          )}
        </button>
      </section>

      {/* Filters Section */}
      {showFilters && (
        <section className="filters-section">
          <div className="filters-header">
            <h3>
              <Icon name="SlidersHorizontal" size={18} />
              Filter Results
            </h3>
            <button className="clear-filters-button" onClick={clearFilters}>
              <Icon name="X" size={14} />
              Clear All
            </button>
          </div>

          <div className="filters-grid">
            {/* Date Range */}
            <div className="filter-group">
              <label className="filter-label">
                <Icon name="Calendar" size={14} />
                Date Range
              </label>
              <div className="date-range-inputs">
                <input
                  type="date"
                  className="filter-input"
                  placeholder="From"
                  value={filters.date_from || ''}
                  onChange={e => updateFilter('date_from', e.target.value)}
                />
                <span>to</span>
                <input
                  type="date"
                  className="filter-input"
                  placeholder="To"
                  value={filters.date_to || ''}
                  onChange={e => updateFilter('date_to', e.target.value)}
                />
              </div>
            </div>

            {/* File Types */}
            <div className="filter-group">
              <label className="filter-label">
                <Icon name="FileType" size={14} />
                File Types
              </label>
              <div className="filter-checkboxes">
                {['PDF', 'TXT', 'JSON', 'CSV', 'DOCX'].map(type => (
                  <label key={type} className="checkbox-label">
                    <input
                      type="checkbox"
                      checked={filters.file_types?.includes(type) || false}
                      onChange={e => {
                        const current = filters.file_types || [];
                        updateFilter(
                          'file_types',
                          e.target.checked
                            ? [...current, type]
                            : current.filter(t => t !== type)
                        );
                      }}
                    />
                    {type}
                  </label>
                ))}
              </div>
            </div>

            {/* Entity Types */}
            <div className="filter-group">
              <label className="filter-label">
                <Icon name="Tag" size={14} />
                Entity Types
              </label>
              <div className="filter-checkboxes">
                {['PERSON', 'ORG', 'LOCATION', 'DATE', 'MONEY'].map(type => (
                  <label key={type} className="checkbox-label">
                    <input
                      type="checkbox"
                      checked={filters.entity_types?.includes(type) || false}
                      onChange={e => {
                        const current = filters.entity_types || [];
                        updateFilter(
                          'entity_types',
                          e.target.checked
                            ? [...current, type]
                            : current.filter(t => t !== type)
                        );
                      }}
                    />
                    {type}
                  </label>
                ))}
              </div>
            </div>

            {/* Project Filter */}
            <div className="filter-group">
              <label className="filter-label">
                <Icon name="Folder" size={14} />
                Project
              </label>
              <input
                type="text"
                className="filter-input"
                placeholder="Project ID or name"
                value={filters.project_id || ''}
                onChange={e => updateFilter('project_id', e.target.value)}
              />
            </div>
          </div>
        </section>
      )}

      {/* Regex Search Panel - Shown when regex mode is selected */}
      {searchMode === 'regex' && (
        <section className="results-section regex-search-section">
          <RegexSearchPanel
            projectId={filters.project_id}
            onMatchClick={(match: RegexMatch) => {
              navigate(`/documents/${match.document_id}`);
            }}
          />
        </section>
      )}

      {/* Results Section - Shown for non-regex modes */}
      {searchMode !== 'regex' && queryFromUrl && (
        <section className="results-section">
          {loading && (
            <div className="results-loading">
              <Icon name="Loader2" size={32} className="spinner" />
              <p>Searching...</p>
            </div>
          )}

          {error && (
            <div className="results-error">
              <Icon name="AlertCircle" size={32} />
              <p>Search failed: {error.message}</p>
            </div>
          )}

          {data && !loading && !error && (
            <>
              {data.warning && <p role="status">{data.warning}</p>}
              <div className="results-header">
                <div className="results-info">
                  <h2>
                    {data.total.toLocaleString()} results for "{data.query}"
                  </h2>
                  <p className="results-meta">
                    {data.mode.charAt(0).toUpperCase() + data.mode.slice(1)} search
                    <span className="separator">â€¢</span>
                    {data.duration_ms.toFixed(0)}ms
                  </p>
                </div>
              </div>

              {data.items.length === 0 && (
                <div className="results-empty">
                  <Icon name="SearchX" size={48} />
                  <h3>No results found</h3>
                  <p>Try adjusting your search query or filters</p>
                </div>
              )}

              <div className="results-list">
                {data.items.map(result => (
                  <SearchResultCard
                    key={`${result.doc_id}-${result.chunk_id || 'doc'}`}
                    result={result}
                    onView={handleViewDocument}
                    onFindSimilar={handleFindSimilar}
                    onAskAbout={handleAskAbout}
                  />
                ))}
              </div>

              {(data.has_more || offset > 0) && (
                <div className="results-pagination">
                  <button className="load-more-button" disabled={!offset || loading}
                    onClick={() => setOffset(Math.max(0, offset - data.limit))}>Previous page</button>
                  <span>{offset + 1}–{offset + data.items.length} of {data.total}</span>
                  <button className="load-more-button" disabled={!data.has_more || loading}
                    onClick={() => setOffset(offset + data.limit)}>Next page</button>
                </div>
              )}
            </>
          )}
        </section>
      )}

      {/* Similar Results Section */}
      {similarDocId && (
        <section className="results-section">
          {similarLoading && (
            <div className="results-loading">
              <Icon name="Loader2" size={32} className="spinner" />
              <p>Finding similar documents...</p>
            </div>
          )}

          {similarResults && !similarLoading && (
            <>
              <div className="results-header">
                <div className="results-info">
                  <h2>
                    <Icon name="GitCompare" size={24} />
                    {similarResults.length} similar documents
                  </h2>
                  <p className="results-meta">
                    Finding documents similar to {similarDocId.substring(0, 8)}...
                  </p>
                </div>
                <button
                  className="clear-similar-button"
                  onClick={() => {
                    setSimilarResults(null);
                    setSearchParams(new URLSearchParams());
                  }}
                >
                  <Icon name="X" size={16} />
                  Clear
                </button>
              </div>

              {similarResults.length === 0 && (
                <div className="results-empty">
                  <Icon name="SearchX" size={48} />
                  <h3>No similar documents found</h3>
                  <p>This feature requires document embeddings. Try running the Embed shard first.</p>
                </div>
              )}

              <div className="results-list">
                {similarResults.map(result => (
                  <SearchResultCard
                    key={`${result.doc_id}-${result.chunk_id || 'doc'}`}
                    result={result}
                    onView={handleViewDocument}
                    onFindSimilar={handleFindSimilar}
                    onAskAbout={handleAskAbout}
                  />
                ))}
              </div>
            </>
          )}
        </section>
      )}

      {/* Empty State */}
      {!queryFromUrl && !similarDocId && !loading && (
        <section className="search-empty-state">
          <Icon name="Search" size={64} className="empty-state-icon" />
          <h2>Start searching</h2>
          <p>Enter a query to search across all documents, entities, and content</p>
          <div className="search-tips">
            <h3>Search tips:</h3>
            <ul>
              <li>
                <Icon name="Sparkles" size={14} />
                <strong>Hybrid:</strong> Best of semantic and keyword search
              </li>
              <li>
                <Icon name="Brain" size={14} />
                <strong>Semantic:</strong> Find conceptually related content
              </li>
              <li>
                <Icon name="Type" size={14} />
                <strong>Keyword:</strong> Exact text matching
              </li>
            </ul>
          </div>
        </section>
      )}

      {/* RAG Chat Panel */}
      <RAGChatPanel
        isOpen={showRAGChat}
        onClose={() => setShowRAGChat(false)}
        initialQuestion={ragInitialQuestion}
      />
    </div>
  );
}
