import { describe, it, expect, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { render } from '../../test/utils';

// Service names in the digest come from telemetry, so the preview must never run its HTML.
const HOSTILE_HTML = '<html><body><li><strong><img src=x onerror="window.pwned=1"></strong></li></body></html>';

const { previewDigest } = vi.hoisted(() => ({ previewDigest: vi.fn() }));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, previewDigest } };
});
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));

import { DigestTab } from '../Settings';

describe('Settings: digest preview', () => {
  it('renders the HTML in a sandboxed frame, not in the page', async () => {
    previewDigest.mockResolvedValue({ subject: 'Weekly', body_html: HOSTILE_HTML, body_text: 'text' });
    const { container } = render(<DigestTab />);

    fireEvent.click(screen.getByText('Preview'));

    const frame = await screen.findByTitle('Digest preview');
    expect(frame.getAttribute('sandbox')).toBe('');
    expect(frame.getAttribute('srcdoc')).toBe(HOSTILE_HTML);
    expect(container.querySelector('img[onerror]')).toBeNull();
  });
});
