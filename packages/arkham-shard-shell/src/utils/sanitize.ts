/**
 * HTML sanitization utilities using DOMPurify.
 *
 * Use these functions to sanitize any user-generated or external HTML
 * before rendering with dangerouslySetInnerHTML.
 */

import DOMPurify from 'dompurify';

/**
 * Preserve document formatting without allowing navigation, external resources,
 * or user-supplied attributes in the Shell.
 */
export function sanitizeHtml(html: string): string {
  return DOMPurify.sanitize(html, {
    ALLOWED_TAGS: [
      'p', 'br', 'strong', 'em', 'b', 'i', 'u',
      'ul', 'ol', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
      'blockquote', 'pre', 'code', 'table', 'thead', 'tbody',
      'tr', 'th', 'td', 'span', 'div', 'mark', 'sub', 'sup',
    ],
    ALLOWED_ATTR: [],
    ALLOW_ARIA_ATTR: false,
    ALLOW_DATA_ATTR: false,
    FORCE_BODY: true,
  });
}

/**
 * Sanitize HTML for search result highlighting.
 * Only allows basic formatting tags used for highlighting matches.
 */
export function sanitizeHighlight(html: string): string {
  return DOMPurify.sanitize(html, {
    ALLOWED_TAGS: ['mark', 'em', 'strong', 'b', 'span'],
    ALLOWED_ATTR: ['class'],
  });
}

/**
 * Sanitize HTML for markdown-rendered content.
 * Allows a broader set of tags typically produced by markdown renderers.
 */
export function sanitizeMarkdown(html: string): string {
  return DOMPurify.sanitize(html, {
    ALLOWED_TAGS: [
      'p', 'br', 'strong', 'em', 'b', 'i', 'u', 's', 'del',
      'ul', 'ol', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
      'blockquote', 'pre', 'code', 'table', 'thead', 'tbody',
      'tr', 'th', 'td', 'a', 'span', 'div', 'mark', 'hr',
      'img', 'figure', 'figcaption', 'sub', 'sup',
    ],
    ALLOWED_ATTR: ['class', 'href', 'target', 'rel', 'src', 'alt', 'title', 'width', 'height'],
    ADD_ATTR: ['target'],
  });
}

/**
 * Strip all HTML tags and return plain text.
 * Use this when you need text-only content.
 */
export function stripHtml(html: string): string {
  return DOMPurify.sanitize(html, {
    ALLOWED_TAGS: [],
    ALLOWED_ATTR: [],
  });
}
